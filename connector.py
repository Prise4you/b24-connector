"""
Bitrix24 → Knowledge Base connector v2.
Полный extract задач со всеми полями, комментариями, ссылками.

Использование:
  python connector.py --dry-run              # собрать документы, не загружать
  python connector.py                        # собрать + сохранить в out/
  python connector.py --skip-admin-check     # без проверки прав (для тестов)
  python connector.py --poll                 # инкрементальный запуск по изменениям

С удалённым управлением (через б24-admin на хостинге):
  python connector.py \
    --config-url https://anit.ru/b24-admin/api/config.php \
    --status-url https://anit.ru/b24-admin/api/status.php \
    --connector-token TOKEN

  Или задать CONNECTOR_TOKEN=... как переменную окружения (для launchd).
"""
import json
import os
import re
import sys
import time
import argparse
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent))
from b24_client import B24Client, B24Error
import security
import sync_health as health

# ─── конфиг ───────────────────────────────────────────────────────────────────

def load_config(path: str = "config.json") -> dict:
    # Если путь относительный — ищем рядом со скриптом
    p = Path(path)
    if not p.is_absolute() and not p.exists():
        p = Path(__file__).parent / path
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def fetch_remote_config(url: str, token: str) -> dict:
    """Скачать config.json с хостинга (GET, X-Connector-Token)."""
    req = urllib.request.Request(
        url + "?raw=1",
        headers={"X-Connector-Token": token},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode())
    # Сохраняем локально как резервную копию
    local = Path(__file__).parent / "config_remote_cache.json"
    local.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(local, 0o600)
    return data


def post_run_status(url: str, token: str, payload: dict) -> bool:
    """Отправить результат прогона на хостинг (POST, X-Connector-Token)."""
    body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "X-Connector-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        if result.get("ok") is True:
            return True
    except Exception as e:
        print(f"  ⚠️  Не удалось отправить статус на хостинг: {e}")
        return False
    print("  ⚠️  Хостинг не подтвердил запись статуса")
    return False


def push_remote_config(url: str, token: str, cfg: dict) -> None:
    """
    Отправить обновлённый config.json обратно на хостинг (POST, тот же
    api/config.php, что использует и панель — принимает X-Connector-Token).
    Нужно вызывать сразу после изменения notebook_id при работе через
    --config-url: без этого id создаваемого ноутбука существует только в
    памяти эфемерного прогона (напр. GitHub Actions раннера) и теряется
    навсегда, вызывая создание нового ноутбука при каждом следующем прогоне.
    """
    body = json.dumps(cfg, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "X-Connector-Token": token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def push_notebook_id_patch(url: str, token: str, kind: str, notebook_id: str,
                            group_id: int = None) -> None:
    """
    Точечно обновить notebook_id ОДНОГО проекта (или CRM) на хостинге, не
    перезаписывая весь config.json. Нужно для matrix-параллелизации
    (несколько job'ов coннектора для разных проектов работают одновременно —
    полная перезапись всего конфига одним из них могла бы затереть
    notebook_id, только что сохранённый другим).
    """
    patch = {"kind": kind, "notebook_id": notebook_id}
    if group_id is not None:
        patch["group_id"] = group_id
    body = json.dumps({"patch": patch}, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json", "X-Connector-Token": token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if json.load(resp).get("ok") is not True:
            raise RuntimeError("Хостинг не подтвердил привязку блокнота")


def fetch_remote_nlm_session(url: str, token: str) -> Optional[str]:
    """
    Скачать живую копию сессии NotebookLM с хостинга (GET, X-Connector-Token).
    Возвращает base64 содержимого storage_state.json или None, если ещё не
    засеяна. Живая копия важнее seed'а из секрета NLM_STORAGE_STATE: она
    ротируется keepalive'ом каждый прогон, а секрет — только холодный старт.
    """
    req = urllib.request.Request(url, headers={"X-Connector-Token": token})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode())
    b64 = data.get("state_b64")
    return b64 if isinstance(b64, str) and b64.strip() else None


def push_remote_nlm_session(url: str, token: str, state_b64: str) -> None:
    """
    Сохранить ротированную сессию NotebookLM обратно на хостинг (POST). Так
    цепочка cookie __Secure-1PSIDTS живёт непрерывно между эфемерными прогонами
    GitHub Actions — иначе замороженный снимок протухает после первого же
    использования (Google ротирует PSIDTS при каждом обращении).
    """
    body = json.dumps({"state_b64": state_b64}, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json", "X-Connector-Token": token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def restore_nlm_session(url: str, token: str) -> bool:
    """
    В начале прогона: использовать серверную копию, только если она жива;
    иначе вернуть seed из секрета. Возвращает True при живой серверной копии.
    """
    import base64, load_notebooklm
    try:
        b64 = fetch_remote_nlm_session(url, token)
    except Exception as e:
        print(f"  ⚠️  Не удалось получить живую сессию NotebookLM с хостинга ({e}), использую seed из секрета")
        return False
    if not b64:
        print("  ℹ️  На хостинге ещё нет живой сессии NotebookLM — использую seed из секрета (холодный старт)")
        return False
    dst = Path(load_notebooklm.DEFAULT_STORAGE)
    seed = dst.read_bytes() if dst.exists() else None
    try:
        raw = base64.b64decode(b64)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
        os.chmod(dst, 0o600)
        if load_notebooklm.session_status().get("ok"):
            print("  ✅ Живая сессия NotebookLM восстановлена с хостинга")
            return True
    except Exception as e:
        print(f"  ⚠️  Не удалось проверить серверную сессию NotebookLM ({e}), использую seed из секрета")
    if seed is not None:
        dst.write_bytes(seed)
        os.chmod(dst, 0o600)
    print("  ⚠️  Серверная сессия NotebookLM истекла — использую seed из секрета")
    return False


def persist_nlm_session(url: str, token: str) -> None:
    """
    В конце прогона: прочитать актуальный (ротированный keepalive'ом за время
    прогона) DEFAULT_STORAGE и сохранить обратно на хостинг. Вызывать ТОЛЬКО
    если сессия жива — иначе затрём последнюю живую копию мусором мёртвого
    токена.
    """
    import base64, load_notebooklm
    try:
        src = Path(load_notebooklm.DEFAULT_STORAGE)
        if not src.exists():
            print("  ⚠️  DEFAULT_STORAGE не найден — нечего сохранять на хостинг")
            return
        raw = src.read_bytes()
        b64 = base64.b64encode(raw).decode()
        push_remote_nlm_session(url, token, b64)
        print("  ✅ Ротированная сессия NotebookLM сохранена на хостинг")
    except Exception as e:
        print(f"  ⚠️  Не удалось сохранить сессию NotebookLM на хостинг ({e})")


def _persist_session_quiet(url: str, token: str) -> None:
    """
    Тихий persist для хука непрерывного зеркалирования (load_notebooklm._run
    зовёт его после каждого успешного CLI-вызова, если storage_state изменился).
    БЕЗ print (иначе +100 строк в лог за прогон) и ПОДНИМАЕТ исключение при сбое —
    load_notebooklm._maybe_persist_session сам поймает и не сдвинет baseline,
    чтобы повторить на следующем вызове. Итог выводится один раз в конце прогона.
    """
    import base64, load_notebooklm
    raw = Path(load_notebooklm.DEFAULT_STORAGE).read_bytes()
    push_remote_nlm_session(url, token, base64.b64encode(raw).decode())


# Версия формулировки промпта дайджеста. Печатается в документ вместо самого промпта:
# по ней видно, каким вопросом получен ответ, без простыни на первом экране.
# Менять при изменении config-шаблона digest.question.
DIGEST_PROMPT_VERSION = "промпт v1"

# Версия формулировки разового обзорного промпта (см. OVERVIEW_QUESTION ниже).
OVERVIEW_PROMPT_VERSION = "обзор v1"

# Разовый промпт «расскажи максимально подробно о проекте целиком» — в отличие
# от digest.question (который параметризуется в config.json на проект и
# ограничен месяцем {month}), этот вопрос один и тот же для всех проектов и не
# привязан к периоду: цель — глубокая сводка по ВСЕЙ истории проекта, а не за
# конкретный месяц. Спрашивается при точечном --digest --group (онбординг),
# но не в общем месячном прогоне: документ «Обзор» создаётся только раз.
OVERVIEW_QUESTION = (
    "Составь максимально подробную сводную информацию о проекте целиком, "
    "на основе ВСЕХ предоставленных источников за всё время.\n\n"
    "Правила:\n"
    "- Отвечай ТОЛЬКО по источникам. Ничего не додумывай.\n"
    "- Если по разделу данных нет — напиши «Нет данных». Не заполняй раздел домыслами.\n"
    "- Каждый факт — с датой и именем участника, если они есть в источнике.\n"
    "- Указывай, из какого источника факт (задача, чат, диалог с клиентом, файл).\n\n"
    "Выдай ровно эти разделы:\n\n"
    "## Общая информация о проекте\n"
    "Что за проект, для какого клиента, когда фактически стартовали работы.\n\n"
    "## Ключевые участники\n"
    "Кто со стороны АНИТ и со стороны клиента участвует, за что каждый отвечает.\n\n"
    "## Технический контур\n"
    "Что настраивали/разрабатывали технически (стек, интеграции, ключевые модули). "
    "Если проект не технический — «Нет данных».\n\n"
    "## Ключевые решения\n"
    "Решения, определившие ход проекта за всё время, и почему они были приняты "
    "(если причина не названа — «причина не указана»).\n\n"
    "## Текущий статус\n"
    "На чём проект находится сейчас, судя по последним по дате материалам.\n\n"
    "## Особенности клиента и риски\n"
    "Стиль общения клиента, важные договорённости, на что обращать внимание в дальнейшей работе."
)

# Русские названия месяцев для читаемых заголовков документов ("Июнь 2026")
# вместо машинного "2026-06" — доки лежат внутри папки проекта/Журнал, поэтому
# заголовку не нужно повторять название проекта (оно и так видно из пути).
MONTHS_RU = {
    "01": "Январь", "02": "Февраль", "03": "Март", "04": "Апрель",
    "05": "Май", "06": "Июнь", "07": "Июль", "08": "Август",
    "09": "Сентябрь", "10": "Октябрь", "11": "Ноябрь", "12": "Декабрь",
}


def _period_ru(month_str: str) -> str:
    """"2026-06" → "Июнь 2026"."""
    year, month = month_str.split("-")
    return f"{MONTHS_RU.get(month, month)} {year}"


def _strip_citation_markers(text: str) -> str:
    """
    NotebookLM иногда вставляет в текст ответа голые футнот-ссылки вида
    «[4, 11, 12]» — без сопоставления с реальным источником это нечитаемый
    шум, а не текст (source_id из references не всегда совпадает с id из
    _list_sources, надёжно смэппить на название источника нельзя — проще и
    честнее убрать). Вырезаем строго числовые группы в скобках, не трогая
    содержательные вставки вида «[tasks.md, 260]», и подчищаем осиротевшие
    пустые буллеты/пунктуацию, которые остаются после вырезания.
    """
    text = re.sub(r'\[\s*\d+(?:\s*,\s*\d+)*\s*\]', '', text)
    text = re.sub(r'(?m)^[ \t]*[*\-][ \t]*[.,!?;:]*[ \t]*$\n?', '', text)
    text = re.sub(r'[ \t]+([.,!?;:])', r'\1', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return text


def _build_digest_markdown(nb_title: str, period_ru: str, question: str, resp: dict) -> tuple:
    """
    Собрать markdown ежемесячного дайджеста из ответа ask_notebook().

    Заголовок H1 совпадает с title документа в AFFiNE (см. affine_digest_push.mjs) —
    иначе документ называется одним, а внутри написано другое. Название проекта
    в H1 не дублируется — документ лежит внутри папки проекта/Журнал в AFFiNE,
    контекст уже даёт путь; nb_title указан рядом с версией промпта строкой ниже.

    Сам текст промпта в документ НЕ печатается: он многострочный и вытеснил бы
    полезное содержимое с первого экрана. Для разбора «почему модель ответила так»
    промпт есть в аудит-копии на хостинге (admin/api/digest.php).

    Ответ модели — НОВЫЙ текст, сгенерированный уже ПОСЛЕ заливки источников в
    NotebookLM, поэтому обычный редакт при выгрузке (_redact_and_save, до
    создания источников) его не касается. Прогоняем через тот же
    security.redact_doc, что и обычные документы синка. Список references из
    ask_notebook() намеренно не выводится отдельным блоком — сырые цитаты с
    UUID источников нечитаемы и рушат текст (см. фидбек пользователя); вместо
    этого зачищаем голые числовые футнот-маркеры прямо из текста ответа.
    Возвращает (markdown, secrets_found).
    """
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    answer_raw = (resp.get("answer") or "").strip()
    answer, n_secrets = security.redact_doc(answer_raw, source_label=f"digest:{nb_title}:answer")
    answer = _strip_citation_markers(answer)
    lines = [
        f"# {period_ru}",
        "",
        f"_Дайджест проекта «{nb_title}» ({DIGEST_PROMPT_VERSION}). Сгенерировано: {ts}_",
        "",
        answer,
    ]
    return "\n".join(lines) + "\n", n_secrets


def _build_overview_markdown(nb_title: str, resp: dict) -> tuple:
    """
    Собрать markdown разового «Обзора» проекта (см. OVERVIEW_QUESTION).
    Та же логика редакта и зачистки цитат, что и в _build_digest_markdown,
    но без периода — обзор охватывает всю историю проекта.
    Возвращает (markdown, secrets_found).
    """
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    answer_raw = (resp.get("answer") or "").strip()
    answer, n_secrets = security.redact_doc(answer_raw, source_label=f"overview:{nb_title}:answer")
    answer = _strip_citation_markers(answer)
    lines = [
        "# Обзор",
        "",
        f"_Обзор проекта «{nb_title}» ({OVERVIEW_PROMPT_VERSION}). Сгенерировано: {ts}_",
        "",
        answer,
    ]
    return "\n".join(lines) + "\n", n_secrets


def _build_ask_markdown(nb_title: str, command_label: str, resp: dict) -> tuple:
    """
    Собрать markdown ответа на интерактивную команду (см. ask.commands в конфиге).

    В отличие от дайджеста/обзора — НЕ пишется в AFFiNE (осознанное решение:
    разовые ad-hoc вопросы не должны засорять базу знаний массой одноразовых
    документов, дайджест уже закрывает роль "durable запись в KB"). Аудит —
    только data/asks/{request_id}.json на хостинге + показ в виджете проекта.

    Та же логика редакта и зачистки цитат, что и в _build_digest_markdown:
    ответ модели — новый текст, сгенерированный ПОСЛЕ заливки источников, обычный
    редакт при выгрузке его не касается — обязателен отдельный проход здесь.
    Возвращает (markdown, secrets_found).
    """
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    answer_raw = (resp.get("answer") or "").strip()
    answer, n_secrets = security.redact_doc(answer_raw, source_label=f"ask:{nb_title}:answer")
    answer = _strip_citation_markers(answer)
    lines = [
        f"# {command_label}",
        "",
        f"_{nb_title}. Сгенерировано: {ts}_",
        "",
        answer,
    ]
    return "\n".join(lines) + "\n", n_secrets


def _post_digest(url: str, token: str, payload: dict) -> None:
    """Отправить сгенерированный дайджест/ask-результат на хостинг (не критичный путь).

    Общий хелпер для digest.php и ask.php — оба принимают такой же
    POST-паттерн (X-Connector-Token + JSON body).
    """
    body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "X-Connector-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        print(f"  ⚠️  Не удалось сохранить результат на хостинге ({url}): {e} — {detail}")
    except Exception as e:
        print(f"  ⚠️  Не удалось сохранить результат на хостинге ({url}): {e}")


def save_config(cfg: dict, args, connector_token: str) -> None:
    """
    Сохранить изменённый конфиг там, откуда он был загружен: на хостинг
    (если работали через --config-url) или в локальный файл.
    """
    if args.config_url and connector_token:
        try:
            push_remote_config(args.config_url, connector_token, cfg)
            print("  Конфиг обновлён на хостинге")
        except Exception as e:
            print(f"  ⚠️  Не удалось сохранить конфиг на хостинге ({e})")
    else:
        with open(args.config, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
        security.harden_config_file(args.config)

# ─── справочники ──────────────────────────────────────────────────────────────

PRIORITY_LABELS = {"0": "Низкий", "1": "Средний", "2": "Высокий"}
STATUS_LABELS = {
    "1": "Ждёт выполнения", "2": "В работе", "3": "Завершена (ожидание)",
    "4": "Отложена",        "5": "Завершена", "6": "Почти просрочена",
    "7": "Просрочена"
}

# ─── обработка текста ─────────────────────────────────────────────────────────

def _extract_urls(text: str) -> list:
    """Вытащить все URL из BBcode [URL=...] и обычных http-ссылок."""
    urls = re.findall(r'\[URL=([^\]]+)\]', text)
    urls += re.findall(r'(?<!\[URL=)https?://\S+', text)
    return list(dict.fromkeys(u.rstrip(']') for u in urls))

_DISK_CACHE = {}  # fid → строка описания (кэш в пределах прогона)

def _resolve_disk_refs(text: str, c: B24Client) -> tuple:
    """
    Найти [DISK FILE ID=xxx] в тексте.
    Резолвить через disk.file.get с кэшем (один ID не запрашивается дважды).
    Вернуть (очищенный текст, список строк с описанием файлов).
    """
    file_notes = []
    ids = re.findall(r'\[DISK FILE ID=n?(\d+)\]', text)
    for fid in ids:
        if fid in _DISK_CACHE:
            file_notes.append(_DISK_CACHE[fid])
            continue
        try:
            f = c.call("disk.file.get", {"id": int(fid)})
            name = f.get("NAME", f"файл #{fid}")
            ext  = f.get("EXTENSION", "")
            size = f.get("SIZE", "")
            note = f"📎 {name} ({ext.upper()}, {size} байт) [ID={fid}]"
        except B24Error:
            note = f"📎 файл #{fid} (удалён или недоступен)"
        _DISK_CACHE[fid] = note
        file_notes.append(note)
    clean = re.sub(r'\[DISK FILE ID=n?\d+\]', '', text)
    return clean, file_notes

def clean_bbcode(text: str, preserve_users: bool = True) -> str:
    """Очистить BBcode, сохранив имена из [USER=xxx]Name[/USER]."""
    if not text:
        return ""
    if preserve_users:
        text = re.sub(r'\[USER=\d+\]([^\[]+)\[/USER\]', r'@\1', text)
    text = re.sub(r'\[URL=([^\]]+)\]([^\[]*)\[/URL\]', r'\2 (\1)', text)
    text = re.sub(r'\[/?[A-Z][A-Z0-9]*[^\]]*\]', '', text)
    return text.strip()

def fmt_date(iso: str) -> str:
    return iso[:10] if iso else ""

def fmt_datetime(iso: str) -> str:
    return iso[:16].replace("T", " ") if iso else ""

# ─── person helpers ───────────────────────────────────────────────────────────

def person_label(obj: dict) -> str:
    """Из embedded объекта {name, workPosition} → строка."""
    if not obj:
        return ""
    name = obj.get("name", "")
    pos  = obj.get("workPosition", "")
    return f"{name} ({pos})" if pos else name

def auditors_label(data) -> str:
    """auditorsData: dict или list → строка имён."""
    if not data:
        return ""
    if isinstance(data, dict):
        items = data.values()
    else:
        items = data
    return ", ".join(person_label(u) for u in items if u)

def accomplices_label(data) -> str:
    if not data:
        return ""
    if isinstance(data, dict):
        items = data.values()
    else:
        items = data
    return ", ".join(person_label(u) for u in items if u)


def _format_multifield(data) -> str:
    """Форматировать CRM-поля phone/email: [{VALUE, VALUE_TYPE}...] → строка."""
    if not data:
        return ""
    if isinstance(data, list):
        return ", ".join(item.get("VALUE", "") for item in data if item.get("VALUE"))
    return str(data)


def _fmt_msg_files(msg: dict) -> list:
    """Извлечь метаданные файлов из сообщения IM."""
    files = msg.get("files") or msg.get("ATTACH") or []
    if isinstance(files, dict):
        files = list(files.values())
    lines = []
    for f in files:
        if not isinstance(f, dict):
            continue
        f_type = (f.get("type") or f.get("TYPE") or "FILE").upper()
        f_name = f.get("name") or f.get("NAME") or "файл"
        f_size = f.get("size") or f.get("SIZE") or ""
        f_url  = f.get("urlDownload") or f.get("link") or ""
        size_str = f" ({f_size} байт)" if f_size else ""
        if f_type == "AUDIO":
            line = f"  🎵 Аудио: {f_name}{size_str}"
        elif f_type == "IMAGE":
            line = f"  🖼 Изображение: {f_name}{size_str}"
        elif f_type == "VIDEO":
            line = f"  🎬 Видео: {f_name}{size_str}"
        else:
            line = f"  📎 Файл: {f_name}{size_str}"
        if f_url:
            line += f" → {str(f_url)[:200]}"
        lines.append(line)
    return lines

_AUDIO_EXTS = {".ogg", ".mp3", ".m4a", ".wav", ".opus", ".flac", ".aiff", ".aac"}


def _download_bytes(url: str) -> bytes:
    """Скачать байты по URL. Возвращает пустые байты при ошибке или HTML-ответе."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "b24-connector/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            ct = resp.headers.get("Content-Type", "")
            if "text/html" in ct:
                return b""
            return resp.read()
    except Exception:
        return b""


def download_audio_from_messages(messages: list, audio_dir: str) -> list:
    """
    Скачать аудиофайлы из сообщений чата в audio_dir.
    Возвращает [(dest_path, title), ...] для загрузки в NotebookLM.
    """
    result = []
    for msg in messages:
        files = msg.get("files") or msg.get("ATTACH") or []
        if isinstance(files, dict):
            files = list(files.values())
        for f in files:
            if not isinstance(f, dict):
                continue
            f_type  = (f.get("type") or f.get("TYPE") or "").upper()
            ext     = ("." + f.get("extension", "").lower()) if f.get("extension") else ""
            f_name  = f.get("name") or f.get("NAME") or f"audio{ext or '.ogg'}"
            url     = f.get("urlDownload") or f.get("link") or ""
            if f_type != "AUDIO" and ext not in _AUDIO_EXTS:
                continue
            if not url:
                continue
            safe_name = re.sub(r'[^\w.\-]', '_', f_name)
            dest = str(Path(audio_dir) / safe_name)
            data = _download_bytes(url)
            if data:
                Path(audio_dir).mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(data)
                kb = len(data) // 1024
                print(f"    🎵 Скачано: {f_name} ({kb} KB)")
                result.append((dest, f"Аудио: {f_name}"))
            else:
                print(f"    ⚠️  Не удалось скачать: {f_name}")
    return result


# ─── EXTRACT ──────────────────────────────────────────────────────────────────

def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]

def extract_tasks_full(c: B24Client, group_id: int) -> list:
    """
    Загрузить все задачи группы с полным набором полей через tasks.task.get.
    Индивидуальные вызовы (не batch) — надёжнее при больших проектах.
    select=* возвращает embedded creator/responsible/auditorsData/accomplicesData/checkListTree.
    """
    print(f"  Загружаю список задач группы {group_id}...")
    ids = [t["id"] for t in c.call_list("tasks.task.list", {
        "filter": {"GROUP_ID": group_id},
        "select": ["ID"],
    }, result_key="tasks")]
    print(f"    Найдено задач: {len(ids)}")

    tasks = []
    for i, tid in enumerate(ids, 1):
        try:
            item = c.call("tasks.task.get", {"taskId": tid, "select": ["*"]})
            if item and isinstance(item, dict) and "task" in item:
                tasks.append(item["task"])
        except B24Error as e:
            print(f"    ⚠️  Задача {tid}: {e} — пропускаю")
        if i % 20 == 0 or i == len(ids):
            print(f"    Загружено: {len(tasks)}/{len(ids)}")
    return tasks

def extract_comments_bulk(c: B24Client, task_ids: list) -> dict:
    """Пакетно загрузить комментарии для всех задач. Возвращает {task_id: [comments]}."""
    print(f"  Загружаю комментарии ({len(task_ids)} задач, batch)...")
    result = {}
    failed_chunks = 0
    for chunk in _chunks(task_ids, 15):
        cmds = {f"c{tid}": ("task.commentitem.getlist",
                            {"TASKID": tid, "ORDER": {"ID": "ASC"}})
                for tid in chunk}
        res = None
        for attempt in range(2):
            try:
                res = c.batch(cmds)
                break
            except B24Error as e:
                if attempt == 0:
                    print(f"    ⚠️  Чанк комментариев не загружен ({e}), повтор...")
                    time.sleep(2.0)
                else:
                    print(f"    ❌ Чанк комментариев пропущен после повтора: {e}")
                    failed_chunks += 1
        if res is None:
            for tid in chunk:
                result.setdefault(str(tid), [])
            continue
        inner = res.get("result", {})
        for tid in chunk:
            item = inner.get(f"c{tid}")
            result[str(tid)] = item if isinstance(item, list) else []
    total = sum(len(v) for v in result.values())
    print(f"    Комментариев всего: {total}" +
          (f" (пропущено чанков: {failed_chunks})" if failed_chunks else ""))
    if failed_chunks:
        raise B24Error("incomplete task comments")
    return result

def extract_group_chat(c: B24Client, group_id: int) -> tuple:
    try:
        dialog = c.call("im.dialog.get", {"DIALOG_ID": f"SG{group_id}"})
    except B24Error as e:
        if "timeout" in str(e).lower() or "HTTP Error" in str(e):
            raise
        print(f"    Чат недоступен: {e}")
        return None, []
    if not dialog:
        return None, []

    print(f"  Загружаю сообщения чата (dialog {dialog.get('id')})...")
    messages = _dialog_history(c, f"SG{group_id}")
    print(f"    Сообщений: {len(messages)}")
    return dialog, messages

def extract_disk_files(c: B24Client, group_id: int) -> list:
    print(f"  Загружаю файлы диска группы {group_id}...")
    try:
        storages = c.call("disk.storage.getlist", {
            "filter": {"ENTITY_TYPE": "group", "ENTITY_ID": group_id}
        })
    except B24Error as e:
        print(f"    Диск недоступен: {e}")
        return []
    if not storages:
        return []
    root_id = storages[0].get("ROOT_OBJECT_ID")
    if not root_id:
        return []
    files = []
    _walk_folder(c, int(root_id), files, depth=0)
    print(f"    Файлов: {len(files)}")
    return files

def _walk_folder(c, folder_id, files, depth):
    if depth > 4:
        return
    try:
        children = c.call("disk.folder.getchildren", {"id": folder_id})
    except B24Error:
        return
    if not isinstance(children, list):
        return
    for item in children:
        if item.get("TYPE") == "folder":
            _walk_folder(c, int(item["ID"]), files, depth + 1)
        else:
            files.append(item)


# ─── содержимое файлов диска (не только метаданные) ───────────────────────────

_ASIS_EXTS = {"pdf", "png", "jpg", "jpeg", "gif", "webp"}
_TEXT_CONVERTIBLE_EXTS = {"docx", "xlsx"}
_INLINE_TEXT_EXTS = {"txt", "md", "csv"}
_MAX_DISK_FILE_BYTES = 20 * 1024 * 1024
_MAX_INLINE_TEXT_BYTES = 100 * 1024


def _disk_file_download_url(c: B24Client, file_id) -> str:
    try:
        f = c.call("disk.file.get", {"id": int(file_id)})
        return f.get("DOWNLOAD_URL", "")
    except B24Error:
        return ""


def convert_docx_to_text(data: bytes) -> str:
    import io
    from docx import Document
    doc = Document(io.BytesIO(data))
    return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())


def convert_xlsx_to_markdown(data: bytes, max_rows: int = 200) -> str:
    import io
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    lines = []
    for ws in wb.worksheets:
        lines.append(f"## Лист «{ws.title}»")
        row_count = 0
        for row in ws.iter_rows(values_only=True):
            if row_count >= max_rows:
                lines.append(f"_...усечено, показаны первые {max_rows} строк_")
                break
            cells = [str(v) if v is not None else "" for v in row]
            if any(cells):
                lines.append("| " + " | ".join(cells) + " |")
            row_count += 1
        lines.append("")
    return "\n".join(lines)


def prepare_disk_attachments(c: B24Client, files: list, group_name: str,
                             proj_dir: str, limit: int = 15) -> tuple:
    """
    Скачать содержимое top-N файлов диска (по дате изменения) и подготовить
    к загрузке в NotebookLM:
      - PDF/изображения — as-is, отдельными бинарными source (NotebookLM
        парсит PDF нативно; конвертация не нужна). Сознательно БЕЗ прогона
        через security.redact_doc — бинарные файлы физически не читаемы
        текстовым фильтром секретов (см. connector/CLAUDE.md).
      - Word (.docx)/Excel (.xlsx) — конвертация в текст, уходит в общий
        docs{} и, значит, через обычный redact_doc наравне с tasks.md и т.д.
      - Мелкие текстовые файлы (.txt/.md/.csv) — встраиваются прямо в
        files.md, не как отдельный source (экономия лимита источников).
    Остальные (вне top-N/неподдерживаемые) — только метаданные, как раньше.

    Возвращает (text_docs, binary_attachments, inline_sections):
      text_docs — {"disk_<file_id>.md": content} для docs{} (пройдёт redact)
      binary_attachments — [(path, title)] для upload_doc as-is
      inline_sections — [str] дополнительные секции для files.md
    """
    text_docs = {}
    binary_attachments = []
    inline_sections = []

    real_files = [f for f in files if f.get("TYPE") != "folder"]
    real_files.sort(key=lambda f: f.get("UPDATE_TIME") or f.get("CREATE_TIME") or "",
                     reverse=True)
    top = real_files[:limit]

    attach_dir = Path(proj_dir) / "disk_attachments"

    for f in top:
        name = f.get("NAME", "")
        ext = (f.get("EXTENSION") or Path(name).suffix.lstrip(".")).lower()
        file_id = f.get("ID")
        size = int(f.get("SIZE") or 0)
        if not file_id or size > _MAX_DISK_FILE_BYTES:
            continue

        if ext in _INLINE_TEXT_EXTS:
            if size > _MAX_INLINE_TEXT_BYTES:
                continue
            url = _disk_file_download_url(c, file_id)
            data = _download_bytes(url) if url else b""
            if not data:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = data.decode("cp1251", errors="replace")
            inline_sections.append(f"\n### {name}\n\n{text[:5000]}\n")
            continue

        if ext not in _ASIS_EXTS and ext not in _TEXT_CONVERTIBLE_EXTS:
            continue

        url = _disk_file_download_url(c, file_id)
        data = _download_bytes(url) if url else b""
        if not data:
            continue

        if ext in _ASIS_EXTS:
            attach_dir.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r'[^\w.\-]', '_', name)
            dest = attach_dir / f"{file_id}_{safe_name}"
            dest.write_bytes(data)
            binary_attachments.append((str(dest), f"{group_name} — Файл: {name}"))
            print(f"    📎 as-is: {name} ({size // 1024} KB)")
        else:
            try:
                if ext == "docx":
                    text = convert_docx_to_text(data)
                else:
                    text = convert_xlsx_to_markdown(data)
            except Exception as e:
                print(f"    ⚠️  не удалось сконвертировать {name}: {e}")
                continue
            if text.strip():
                text_docs[f"disk_{file_id}.md"] = (
                    f"# {group_name} — {name}\n\n{text}"
                )
                print(f"    📄 сконвертирован: {name} ({len(text)} симв.)")

    return text_docs, binary_attachments, inline_sections

# ─── EXTRACT: CRM ─────────────────────────────────────────────────────────────

def extract_crm_companies(c: B24Client, ids: list) -> list:
    print("  Загружаю компании CRM...")
    select = ["ID", "TITLE", "INDUSTRY", "PHONE", "EMAIL",
              "WEB", "ADDRESS", "COMMENTS", "DATE_CREATE", "DATE_MODIFY",
              "ASSIGNED_BY_ID", "SOURCE_ID"]
    if ids:
        companies = []
        for company_id in ids:
            try:
                raw = c.call("crm.company.get", {"id": company_id, "select": select})
            except Exception as e:
                print(f"    ⚠️  CRM компания {company_id}: {e} — пропущена")
                continue
            if raw:
                companies.append(raw)
    else:
        companies = list(c.call_list("crm.company.list", {"select": select}))
    print(f"    Компаний: {len(companies)}")
    return companies


def extract_crm_contacts(c: B24Client, ids: list) -> list:
    print("  Загружаю контакты CRM...")
    select = ["ID", "NAME", "LAST_NAME", "SECOND_NAME",
              "PHONE", "EMAIL", "COMPANY_ID", "COMPANY_TITLE",
              "POST", "SOURCE_ID", "DATE_CREATE", "DATE_MODIFY",
              "ASSIGNED_BY_ID", "COMMENTS"]
    if ids:
        contacts = []
        for contact_id in ids:
            try:
                raw = c.call("crm.contact.get", {"id": contact_id, "select": select})
            except Exception as e:
                print(f"    ⚠️  CRM контакт {contact_id}: {e} — пропущен")
                continue
            if raw:
                contacts.append(raw)
    else:
        contacts = list(c.call_list("crm.contact.list", {"select": select}))
    print(f"    Контактов: {len(contacts)}")
    return contacts


def extract_crm_deals(c: B24Client, company_ids: list = None) -> list:
    print("  Загружаю сделки CRM...")
    params = {
        "select": ["ID", "TITLE", "STAGE_ID", "OPPORTUNITY", "CURRENCY_ID",
                   "COMPANY_ID", "CONTACT_ID", "ASSIGNED_BY_ID",
                   "CLOSEDATE", "DATE_CREATE", "COMMENTS"],
        "filter": {"ACTIVE": "Y"},
    }
    if company_ids:
        params["filter"]["COMPANY_ID"] = company_ids
    deals = list(c.call_list("crm.deal.list", params))
    print(f"    Сделок: {len(deals)}")
    return deals


def extract_crm_contacts_by_company(c: B24Client, company_ids: list) -> list:
    """Контакты, привязанные к указанным компаниям (фильтр COMPANY_ID)."""
    if not company_ids:
        return []
    print("  Загружаю контакты компаний CRM...")
    select = ["ID", "NAME", "LAST_NAME", "SECOND_NAME",
              "PHONE", "EMAIL", "COMPANY_ID", "COMPANY_TITLE",
              "POST", "SOURCE_ID", "DATE_CREATE", "DATE_MODIFY",
              "ASSIGNED_BY_ID", "COMMENTS"]
    contacts = list(c.call_list("crm.contact.list", {
        "select": select,
        "filter": {"COMPANY_ID": company_ids},
    }))
    print(f"    Контактов: {len(contacts)}")
    return contacts


def extract_crm_smart(c: B24Client, company_ids: list = None) -> list:
    print("  Загружаю смарт-процессы CRM...")
    try:
        raw = c.call("crm.type.list", {})
        types = raw.get("types") or [] if isinstance(raw, dict) else []
    except Exception:
        return []
    want = set(str(x) for x in (company_ids or []))
    items = []
    for t in types:
        entity_type_id = t.get("entityTypeId")
        if not entity_type_id:
            continue
        try:
            params = {
                "entityTypeId": entity_type_id,
                "select": ["id", "title", "stageId", "assignedById",
                           "companyId", "createdTime", "updatedTime"],
            }
            if want:
                params["filter"] = {"companyId": list(want)}
            rows = c.call_list("crm.item.list", params)
            # подстраховка: если фильтр по companyId не отработал на стороне Б24,
            # отсеиваем в Python (оставляем только элементы с нужной компанией)
            if want:
                rows = [r for r in rows if str(r.get("companyId") or "") in want]
            for r in rows:
                r["_typeName"] = t.get("title", f"Тип {entity_type_id}")
            items.extend(rows)
        except Exception:
            pass
    print(f"    Смарт-элементов: {len(items)}")
    return items


_TIMELINE_MAX_PER_ENTITY = 100  # cap на карточку — не тянуть всю историю старой сделки


def extract_crm_timeline(c: B24Client, entities: list) -> list:
    """
    История комментариев (crm.timeline.comment.list) по списку сущностей
    entities: [{"type": "company"|"contact"|"deal", "id": ..., "name": ...}].
    Ограничено _TIMELINE_MAX_PER_ENTITY на карточку — не вся история, а
    последние записи (сортировка по CREATED, свежие первыми).
    """
    print("  Загружаю историю комментариев CRM (timeline)...")
    result = []
    for ent in entities:
        entity_type, entity_id = ent.get("type"), ent.get("id")
        if not entity_type or not entity_id:
            continue
        try:
            rows = list(c.call_list("crm.timeline.comment.list", {
                "filter": {"ENTITY_ID": entity_id, "ENTITY_TYPE": entity_type},
                "select": ["ID", "CREATED", "AUTHOR_ID", "COMMENT"],
            }))
        except B24Error:
            continue
        rows.sort(key=lambda r: r.get("CREATED") or "", reverse=True)
        for r in rows[:_TIMELINE_MAX_PER_ENTITY]:
            r["_entity_name"] = ent.get("name", f"{entity_type} #{entity_id}")
        result.extend(rows[:_TIMELINE_MAX_PER_ENTITY])
    print(f"    Комментариев (timeline): {len(result)}")
    return result


def extract_crm_activities(c: B24Client, entities: list) -> list:
    """
    Завершённые активности (звонки/письма/встречи, БЕЗ записи звонка —
    только метаданные: тема, направление, дата) через crm.activity.list.
    entities: [{"type": "company"|"contact"|"deal", "id": ..., "name": ...}].
    """
    print("  Загружаю активности CRM...")
    _OWNER_TYPE_ID = {"company": 4, "contact": 3, "deal": 2}
    result = []
    for ent in entities:
        entity_type, entity_id = ent.get("type"), ent.get("id")
        owner_type_id = _OWNER_TYPE_ID.get(entity_type)
        if not owner_type_id or not entity_id:
            continue
        try:
            rows = list(c.call_list("crm.activity.list", {
                "filter": {"OWNER_TYPE_ID": owner_type_id, "OWNER_ID": entity_id,
                           "COMPLETED": "Y"},
                "select": ["ID", "SUBJECT", "DESCRIPTION", "DIRECTION",
                           "TYPE_ID", "CREATED", "END_TIME"],
            }))
        except B24Error:
            continue
        rows.sort(key=lambda r: r.get("CREATED") or "", reverse=True)
        for r in rows[:_TIMELINE_MAX_PER_ENTITY]:
            r["_entity_name"] = ent.get("name", f"{entity_type} #{entity_id}")
        result.extend(rows[:_TIMELINE_MAX_PER_ENTITY])
    print(f"    Активностей: {len(result)}")
    return result


# ─── TRANSFORM: задачи ────────────────────────────────────────────────────────

def build_tasks_doc(tasks: list, group_name: str, c: B24Client,
                    comments_by_task: dict) -> str:
    # Кэш id→title для резолва parentId
    task_titles = {t["id"]: t.get("title", f"#{t['id']}") for t in tasks}

    lines = [
        f"# {group_name} — Задачи и обсуждения",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Всего задач: {len(tasks)}_",
        ""
    ]

    for t in tasks:
        tid     = t.get("id", "")
        title   = t.get("title", "")
        status  = STATUS_LABELS.get(str(t.get("status", "")), t.get("status", ""))
        priority = PRIORITY_LABELS.get(str(t.get("priority", "1")), "Средний")

        creator     = person_label(t.get("creator") or {})
        responsible = person_label(t.get("responsible") or {})
        auditors    = auditors_label(t.get("auditorsData") or t.get("auditors") or [])
        accomplices = accomplices_label(t.get("accomplicesData") or t.get("accomplices") or [])

        created  = fmt_date(t.get("createdDate", ""))
        deadline = fmt_date(t.get("deadline", ""))
        closed   = fmt_datetime(t.get("closedDate", ""))
        changed  = fmt_datetime(t.get("changedDate", ""))

        # Закрыл
        closed_by_id = t.get("closedBy", "")
        closed_by = ""
        if closed_by_id:
            # Имя закрывшего: если совпадает с creator/responsible — берём оттуда
            for role_obj in [t.get("creator"), t.get("responsible")]:
                if role_obj and str(role_obj.get("id", "")) == str(closed_by_id):
                    closed_by = role_obj.get("name", str(closed_by_id))
                    break
            if not closed_by:
                # Ищем в наблюдателях
                aud = t.get("auditorsData") or {}
                if isinstance(aud, dict) and str(closed_by_id) in aud:
                    closed_by = aud[str(closed_by_id)].get("name", str(closed_by_id))
                else:
                    closed_by = str(closed_by_id)

        parent_id = t.get("parentId")
        parent_str = f"подзадача → «{task_titles.get(str(parent_id), f'#{parent_id}')}»" if parent_id else ""

        task_control = "да" if t.get("taskControl") == "Y" else ""
        crm_link = t.get("ufCrmTask") or ""

        # Теги
        tags_raw = t.get("tags") or []
        if isinstance(tags_raw, dict):
            tags_raw = list(tags_raw.values())
        tags = ", ".join(str(tg.get("title", tg)) if isinstance(tg, dict) else str(tg)
                         for tg in tags_raw)

        # Описание: извлечь URL и файловые ссылки
        raw_desc = t.get("description", "") or ""
        urls = _extract_urls(raw_desc)
        raw_desc, file_refs = _resolve_disk_refs(raw_desc, c)
        desc = clean_bbcode(raw_desc)

        # Чеклист
        checklist = []
        tree = t.get("checkListTree") or {}
        for node in (tree.get("descendants") or []):
            f = node.get("fields", {})
            if f.get("title"):
                mark = "✅" if f.get("isComplete") else "⬜"
                checklist.append(f"{mark} {f['title']}")

        # Прикреплённые файлы
        attached_file_ids = t.get("ufTaskWebdavFiles") or []

        # ─── формируем секцию задачи ─────────────────────────────────────────
        lines.append(f"## Задача #{tid}: {title}")

        meta = []
        meta.append(f"**Статус:** {status}")
        meta.append(f"**Приоритет:** {priority}")
        if creator:
            meta.append(f"**Постановщик:** {creator}")
        if responsible:
            meta.append(f"**Ответственный:** {responsible}")
        if accomplices:
            meta.append(f"**Соисполнители:** {accomplices}")
        if auditors:
            meta.append(f"**Наблюдатели:** {auditors}")
        if created:
            meta.append(f"**Создана:** {created}")
        if deadline:
            meta.append(f"**Дедлайн:** {deadline}")
        if closed:
            closed_info = f"**Закрыта:** {closed}"
            if closed_by:
                closed_info += f" ({closed_by})"
            meta.append(closed_info)
        if changed:
            meta.append(f"**Изменена:** {changed}")
        if parent_str:
            meta.append(f"**{parent_str}**")
        if task_control:
            meta.append(f"**Требует проверки:** {task_control}")
        if crm_link:
            meta.append(f"**CRM:** {crm_link}")
        if tags:
            meta.append(f"**Теги:** {tags}")
        lines.append("  ".join(meta))

        if desc:
            lines.append("")
            lines.append(desc[:2000])

        if urls:
            lines.append("")
            lines.append("**Ссылки в описании:**")
            for u in urls[:10]:
                lines.append(f"- {u}")

        if file_refs:
            lines.append("")
            for fr in file_refs:
                lines.append(fr)

        if attached_file_ids:
            lines.append("")
            lines.append(f"**Прикреплённые файлы (IDs):** {', '.join(str(i) for i in attached_file_ids)}")

        if checklist:
            lines.append("")
            lines.append("**Чеклист:**")
            for item in checklist:
                lines.append(f"  {item}")

        if comments_by_task is not None:
            comments = comments_by_task.get(str(tid), [])
            if comments:
                lines.append("")
                lines.append("**Комментарии:**")
                for cm in comments:
                    author = cm.get("AUTHOR_NAME", str(cm.get("AUTHOR_ID", "")))
                    dt     = fmt_datetime(cm.get("POST_DATE", ""))
                    raw_cm = cm.get("POST_MESSAGE", "") or ""
                    cm_urls = _extract_urls(raw_cm)
                    raw_cm, cm_files = _resolve_disk_refs(raw_cm, c)
                    text = clean_bbcode(raw_cm)
                    if text:
                        lines.append(f"- [{dt}] **{author}:** {text[:800]}")
                    for u in cm_urls[:5]:
                        lines.append(f"  → {u}")
                    for fr in cm_files:
                        lines.append(f"  {fr}")

        lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines)

# ─── TRANSFORM: чат ───────────────────────────────────────────────────────────

def build_chat_doc(dialog: dict, messages: list, group_name: str) -> str:
    name = (dialog.get("name", group_name) if dialog else group_name)
    lines = [
        f"# {group_name} — Чат группы",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Название: {name}_",
        f"_Сообщений в выгрузке: {len(messages)}_",
        ""
    ]
    for msg in reversed(messages):
        author = msg.get("authorId", "")
        date   = fmt_date(msg.get("date") or msg.get("DATE_CREATE", ""))
        text   = clean_bbcode(msg.get("text") or msg.get("MESSAGE", ""))
        if text:
            lines.append(f"[{date}] **ID{author}:** {text[:800]}")
        for fl in _fmt_msg_files(msg):
            lines.append(fl)
    return "\n".join(lines)

# ─── TRANSFORM: файлы диска ───────────────────────────────────────────────────

def build_files_doc(files: list, group_name: str, inline_sections: list = None) -> str:
    lines = [
        f"# {group_name} — Файлы на диске",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Всего файлов: {len(files)}_",
        ""
    ]
    for f in files:
        name    = f.get("NAME", "")
        size    = f.get("SIZE", "")
        created = fmt_date(f.get("CREATE_TIME", ""))
        ext     = f.get("EXTENSION", "").upper()
        lines.append(f"- **{name}** ({ext}, {size} байт, загружен {created})")
    if inline_sections:
        lines.append("")
        lines.append("## Содержимое небольших текстовых файлов")
        lines.extend(inline_sections)
    return "\n".join(lines)

# ─── TRANSFORM: CRM ───────────────────────────────────────────────────────────

def build_crm_companies_doc(companies: list) -> str:
    lines = [
        "# CRM — Компании",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Всего компаний: {len(companies)}_",
        ""
    ]
    for co in companies:
        name = co.get("TITLE") or f"Компания #{co.get('ID')}"
        lines.append(f"## {name}")
        meta = [f"**ID:** {co.get('ID')}"]
        if co.get("INDUSTRY"):
            meta.append(f"**Отрасль:** {co['INDUSTRY']}")
        phones = _format_multifield(co.get("PHONE"))
        if phones:
            meta.append(f"**Телефон:** {phones}")
        emails = _format_multifield(co.get("EMAIL"))
        if emails:
            meta.append(f"**Email:** {emails}")
        web = _format_multifield(co.get("WEB"))
        if web:
            meta.append(f"**Сайт:** {web}")
        if co.get("ADDRESS"):
            meta.append(f"**Адрес:** {co['ADDRESS']}")
        created = fmt_date(co.get("DATE_CREATE", ""))
        if created:
            meta.append(f"**Создана:** {created}")
        if meta:
            lines.append("  ".join(meta))
        comments = clean_bbcode(co.get("COMMENTS") or "")
        if comments:
            lines.append(f"**Заметки:** {comments[:500]}")
        lines.append("")
        lines.append("---")
        lines.append("")
    return "\n".join(lines)


def build_crm_contacts_doc(contacts: list) -> str:
    lines = [
        "# CRM — Контакты",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Всего контактов: {len(contacts)}_",
        ""
    ]
    for ct in contacts:
        parts = [ct.get("LAST_NAME", ""), ct.get("NAME", ""), ct.get("SECOND_NAME", "")]
        full_name = " ".join(p for p in parts if p).strip() or f"Контакт #{ct.get('ID')}"
        lines.append(f"## {full_name}")
        meta = [f"**ID:** {ct.get('ID')}"]
        if ct.get("POST"):
            meta.append(f"**Должность:** {ct['POST']}")
        if ct.get("COMPANY_TITLE"):
            meta.append(f"**Компания:** {ct['COMPANY_TITLE']}")
        phones = _format_multifield(ct.get("PHONE"))
        if phones:
            meta.append(f"**Телефон:** {phones}")
        emails = _format_multifield(ct.get("EMAIL"))
        if emails:
            meta.append(f"**Email:** {emails}")
        created = fmt_date(ct.get("DATE_CREATE", ""))
        if created:
            meta.append(f"**Создан:** {created}")
        if meta:
            lines.append("  ".join(meta))
        comments = clean_bbcode(ct.get("COMMENTS") or "")
        if comments:
            lines.append(f"**Заметки:** {comments[:500]}")
        lines.append("")
        lines.append("---")
        lines.append("")
    return "\n".join(lines)


def build_crm_deals_doc(deals: list) -> str:
    lines = [
        "# CRM — Сделки",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Всего сделок: {len(deals)}_",
        ""
    ]
    for d in deals:
        title = d.get("TITLE") or f"Сделка #{d.get('ID')}"
        lines.append(f"## {title}")
        meta = [f"**ID:** {d.get('ID')}"]
        if d.get("STAGE_ID"):
            meta.append(f"**Стадия:** {d['STAGE_ID']}")
        if d.get("OPPORTUNITY"):
            currency = d.get("CURRENCY_ID", "")
            meta.append(f"**Сумма:** {d['OPPORTUNITY']} {currency}".strip())
        if d.get("CLOSEDATE"):
            meta.append(f"**Дата закрытия:** {fmt_date(d['CLOSEDATE'])}")
        created = fmt_date(d.get("DATE_CREATE", ""))
        if created:
            meta.append(f"**Создана:** {created}")
        if meta:
            lines.append("  ".join(meta))
        comments = clean_bbcode(d.get("COMMENTS") or "")
        if comments:
            lines.append(f"**Комментарии:** {comments[:500]}")
        lines.append("")
        lines.append("---")
        lines.append("")
    return "\n".join(lines)


def build_crm_smart_doc(items: list) -> str:
    lines = [
        "# CRM — Смарт-процессы",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Всего элементов: {len(items)}_",
        ""
    ]
    # Группируем по типу
    from collections import defaultdict
    by_type: dict = defaultdict(list)
    for item in items:
        by_type[item.get("_typeName", "Неизвестный тип")].append(item)
    for type_name, type_items in by_type.items():
        lines.append(f"## {type_name} ({len(type_items)} эл.)")
        lines.append("")
        for it in type_items:
            title = it.get("title") or f"#{it.get('id', '')}"
            stage = it.get("stageId", "")
            created = fmt_date(it.get("createdTime", ""))
            row = f"- **{title}** (ID {it.get('id', '')})"
            if stage:
                row += f" | стадия: {stage}"
            if created:
                row += f" | создан: {created}"
            lines.append(row)
        lines.append("")
    return "\n".join(lines)


_ACTIVITY_DIRECTION_LABELS = {"1": "входящая", "2": "исходящая"}


def build_crm_timeline_doc(comments: list, activities: list) -> str:
    """История активности CRM: комментарии таймлайна + завершённые активности,
    сгруппированные по карточке (entity_name)."""
    lines = [
        "# CRM — История активности",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Комментариев: {len(comments)}, активностей: {len(activities)}_",
        ""
    ]
    from collections import defaultdict
    by_entity: dict = defaultdict(lambda: {"comments": [], "activities": []})
    for c in comments:
        by_entity[c.get("_entity_name", "?")]["comments"].append(c)
    for a in activities:
        by_entity[a.get("_entity_name", "?")]["activities"].append(a)

    for entity_name, data in by_entity.items():
        lines.append(f"## {entity_name}")
        if data["comments"]:
            lines.append("**Комментарии:**")
            for cm in data["comments"]:
                dt = fmt_datetime(cm.get("CREATED", ""))
                text = clean_bbcode(cm.get("COMMENT", ""))
                if text:
                    lines.append(f"- [{dt}] {text[:600]}")
        if data["activities"]:
            lines.append("**Активности:**")
            for a in data["activities"]:
                dt = fmt_datetime(a.get("CREATED", ""))
                subj = a.get("SUBJECT", "") or "(без темы)"
                direction = _ACTIVITY_DIRECTION_LABELS.get(str(a.get("DIRECTION", "")), "")
                row = f"- [{dt}] {subj}"
                if direction:
                    row += f" ({direction})"
                lines.append(row)
        lines.append("")
        lines.append("---")
        lines.append("")
    return "\n".join(lines)


# ─── EXTRACT: открытые линии ──────────────────────────────────────────────────

def _get_chat_messages(c: B24Client, chat_id) -> list:
    """Загрузить все сообщения чата по CHAT_ID с пагинацией."""
    return _dialog_history(c, f"chat{chat_id}")


def _dialog_history(c, dialog):
    messages = []
    cursor = None
    deadline = time.monotonic() + 900
    while True:
        if time.monotonic() >= deadline:
            raise B24Error("chat history timeout")
        params = {"DIALOG_ID": dialog, "LIMIT": 50}
        if cursor is not None:
            params["LAST_ID"] = cursor
        raw = c.call("im.dialog.messages.get", params)
        page = raw.get("messages") if isinstance(raw, dict) else raw
        if isinstance(page, dict):
            page = list(page.values())
        if not isinstance(page, list):
            raise B24Error("invalid chat page")
        if not page:
            return messages
        try:
            ids = [int(m.get("id") or m.get("ID")) for m in page]
        except (TypeError, ValueError, AttributeError):
            raise B24Error("invalid message ID") from None
        if min(ids) <= 0 or (cursor is not None and max(ids) >= cursor):
            raise B24Error("chat cursor did not advance")
        cursor = min(ids)
        messages.extend(page)
        if len(page) < 50 and not (isinstance(raw, dict) and raw.get("hasNextPage")):
            return messages


def build_specific_chat_doc(messages: list, chat_id: int, group_name: str) -> str:
    """Документ для конкретного чата по его ID."""
    lines = [
        f"# {group_name} — Чат {chat_id}",
        f"_Сгенерировано: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_",
        f"_Сообщений: {len(messages)}_",
        ""
    ]
    for msg in reversed(messages):
        author = (msg.get("authorName") or msg.get("AUTHOR_NAME")
                  or f"ID{msg.get('authorId', msg.get('AUTHOR_ID', ''))}")
        date   = fmt_datetime(msg.get("date") or msg.get("DATE_CREATE", ""))
        text   = clean_bbcode(msg.get("text") or msg.get("MESSAGE", ""))
        if text:
            lines.append(f"[{date}] **{author}:** {text[:600]}")
        for fl in _fmt_msg_files(msg):
            lines.append(fl)
    return "\n".join(lines)


# ─── SAVE ─────────────────────────────────────────────────────────────────────

def save_docs(docs: dict, out_dir: str):
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    for name, content in docs.items():
        path = Path(out_dir) / name
        path.write_text(content, encoding="utf-8")
        kb = len(content.encode("utf-8")) // 1024
        print(f"  Записан: {path} ({len(content.splitlines())} строк, {kb} KB)")

# ─── helpers ──────────────────────────────────────────────────────────────────

def _get_group_name(c: B24Client, group_id: int) -> str:
    try:
        st = c.call("disk.storage.getlist", {"filter": {"ENTITY_TYPE": "group", "ENTITY_ID": group_id}})
        if st:
            return st[0].get("NAME", f"Проект {group_id}")
    except B24Error:
        pass
    return f"Проект {group_id}"


def _redact_and_save(docs: dict, out_dir: str, prefix: str = "") -> tuple:
    """Редактировать секреты и сохранить. Возвращает (redacted_docs, secrets_total)."""
    print(f"\n{'─'*50}")
    print("🔐 Сканирую документы на секреты...")
    redacted = {}
    total = 0
    for name, content in docs.items():
        label = f"{prefix}{name}" if prefix else name
        cleaned, count = security.redact_doc(content, source_label=label)
        redacted[name] = cleaned
        marker = f"⚠️  найдено {count}" if count else "✅ чисто"
        print(f"  {name}: {marker}")
        total += count
    save_docs(redacted, out_dir)
    return redacted, total


def _load_to_nlm(c_cfg: dict, out_dir: str, doc_names: list,
                 group_name: str, cfg: dict, cfg_path: str, cfg_key: str):
    """Загрузить документы в NotebookLM, сохранить notebook_id обратно в config."""
    import load_notebooklm
    nb_id = c_cfg.get("notebook_id", "")
    new_id = load_notebooklm.load_to_notebooklm(out_dir, nb_id, group_name, doc_names)
    if new_id and new_id != nb_id:
        # Записать новый id обратно в нужное место конфига
        _set_nested(cfg, cfg_key, new_id)
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
        security.harden_config_file(cfg_path)
    print(f"✅ NotebookLM: https://notebooklm.google.com/notebook/{new_id}")
    return new_id


def _set_nested(d: dict, path: str, value):
    """Установить значение по пути 'a.b.c' в словаре."""
    keys = path.split(".")
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    d[keys[-1]] = value


# ─── MAIN ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--config-url",     default="", help="URL /api/config.php на хостинге")
    parser.add_argument("--status-url",     default="", help="URL /api/status.php на хостинге")
    parser.add_argument("--connector-token", default="", help="X-Connector-Token (или задать CONNECTOR_TOKEN=...)")
    parser.add_argument("--nlm-session-url", default="", help="URL /api/nlm_session.php — живая самообновляющаяся сессия NotebookLM")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-admin-check", action="store_true")
    parser.add_argument("--bind", action="store_true")
    parser.add_argument("--poll", action="store_true")
    parser.add_argument("--group", type=int, help="Обработать только указанный group_id")
    parser.add_argument("--crm-only", action="store_true",
                         help="Пропустить проекты, синхронизировать только глобальный CRM-блок (для matrix-параллелизации)")
    parser.add_argument("--full-inventory", action="store_true",
                         help="Полная инвентаризация аккаунта NotebookLM (list_notebooks) — "
                              "ТОЛЬКО по ручному запросу из админки, не для расписания/webhook")
    parser.add_argument("--digest", action="store_true",
                         help="Ежемесячный дайджест проектов с digest.enabled=true — "
                              "фиксированный вопрос в NotebookLM, markdown на хостинг "
                              "+ JSON-выгрузка для отдельного AFFiNE-шага. Свой job.")
    parser.add_argument("--ask", action="store_true",
                         help="Один интерактивный ask-запрос из вкладки проекта в Б24 "
                              "(--ask-request-id/--ask-group-id/--ask-command-id обязательны). "
                              "Свой job, своя (изолированная) сессия NotebookLM — не пересекается "
                              "по concurrency с sync/full_inventory/digest.")
    parser.add_argument("--ask-request-id", default="", help="ID интерактивного запроса (для ask.php)")
    parser.add_argument("--ask-group-id", type=int, default=0, help="group_id проекта для ask-запроса")
    parser.add_argument("--ask-command-id", default="", help="id команды из ask.commands в конфиге")
    args = parser.parse_args()
    if args.group is not None and args.group <= 0:
        parser.error("--group должен быть положительным group_id")

    connector_token = args.connector_token or os.environ.get("CONNECTOR_TOKEN", "")
    nlm_session_url = args.nlm_session_url or os.environ.get("NLM_SESSION_URL", "")
    nlm_auth_mode = os.environ.get("NLM_AUTH_MODE", "legacy").strip().lower()
    if nlm_auth_mode not in ("legacy", "master"):
        raise ValueError("NLM_AUTH_MODE должен быть legacy или master")
    if nlm_auth_mode == "master":
        master_token_path = Path.home() / ".notebooklm/profiles/default/master_token.json"
        if not master_token_path.is_file():
            raise RuntimeError("Master token NotebookLM не установлен")
        if not connector_token or (not args.full_inventory and not args.config_url):
            raise RuntimeError("Master mode требует доступ к актуальному конфигу")
        # Сессия служебного аккаунта перевыпускается локально. Старую копию
        # Beget другого аккаунта нельзя ни читать, ни перезаписывать.
        nlm_session_url = ""

    # ── Живая сессия NotebookLM: восстановить с хостинга поверх seed'а ────────
    # Секрет NLM_STORAGE_STATE (восстановленный workflow'ом в DEFAULT_STORAGE) —
    # только холодный старт. Живая копия на хостинге ротируется каждый прогон,
    # поэтому она приоритетнее. Делать ДО первого обращения к NLM (в т.ч.
    # full_inventory).
    if nlm_session_url and connector_token:
        print(f"→ Восстанавливаю живую сессию NotebookLM с {nlm_session_url} ...")
        restore_nlm_session(nlm_session_url, connector_token)
        # Непрерывное зеркалирование: load_notebooklm._run после каждого
        # успешного CLI-вызова, если storage_state изменился (ротация PSIDTS),
        # POST'ит его на хостинг. Так хостинг-копия отстаёт от диска раннера
        # максимум на один вызов — таймаут/сбой почти не рвут цепочку.
        import load_notebooklm
        try:
            load_notebooklm._last_persist_mtime = os.path.getmtime(
                load_notebooklm.DEFAULT_STORAGE)  # baseline: сам restore не триггерит
        except OSError:
            pass
        load_notebooklm.SESSION_PERSIST_HOOK = (
            lambda: _persist_session_quiet(nlm_session_url, connector_token))

    # ── Полная инвентаризация NotebookLM: не трогает Bitrix24/проекты/CRM ────
    if args.full_inventory:
        print("→ Полная инвентаризация NotebookLM (весь аккаунт)...")
        import load_notebooklm
        notebooks = load_notebooklm.list_notebooks(with_source_counts=True)
        payload = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
            "notebooks_full": notebooks,
        }
        if args.status_url and connector_token:
            post_run_status(args.status_url, connector_token, payload)
            print(f"✅ Инвентаризация отправлена на {args.status_url}: {len(notebooks)} ноутбуков")
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        # Инвентаризация тоже ротирует сессию — сохранить свежую копию на хостинг,
        # если получили непустой список (список пуст = сессия скорее мертва).
        if nlm_session_url and connector_token and notebooks:
            persist_nlm_session(nlm_session_url, connector_token)
        return

    # ── Загрузка конфига (с хостинга или из файла) ────────────────────────────
    _run_start = time.time()
    if args.config_url and connector_token:
        print(f"Загружаю конфиг с {args.config_url} ...")
        try:
            cfg = fetch_remote_config(args.config_url, connector_token)
            print("  Конфиг получен с хостинга")
        except Exception as e:
            if nlm_auth_mode == "master":
                if health.temporary_error(e):
                    health.report("network")
                raise RuntimeError("Не удалось получить актуальный конфиг в master mode") from None
            print(f"  ⚠️  Не удалось получить конфиг с хостинга ({e}), использую локальный")
            cfg = load_config(args.config)
    else:
        cfg     = load_config(args.config)
    webhook = cfg.get("webhook_url") or os.environ.get("BITRIX24_WEBHOOK", "")
    inc     = cfg.get("include", {})
    out_dir = cfg.get("output_dir", "out")
    nlm_on  = cfg.get("targets", {}).get("notebooklm", {}).get("enabled", False)
    dedupe_mode = cfg.get("dedupe_mode", "dry_run")  # "dry_run" | "delete" | "off"

    # Поддержка нового (projects[]) и старого (group_id) форматов конфига
    projects = cfg.get("projects")
    if not projects:
        old_nb = cfg.get("targets", {}).get("notebooklm", {}).get("notebook_id", "")
        projects = [{"group_id": int(cfg["group_id"]), "notebook_id": old_nb}]

    shadow_groups = set()
    if nlm_auth_mode == "master" and not args.ask and not args.dry_run:
        active = health.active_projects(projects)
        kept = {id(row) for row in active}
        shadow_groups = {health.group_id(row) for row in projects if id(row) not in kept}
        for gid in sorted(shadow_groups):
            print(f"Ignored empty duplicate binding for group {gid}")
        projects = active

    pilot_notebook_id = os.environ.get("NLM_PILOT_NOTEBOOK_ID", "")
    if os.environ.get("NLM_PILOT_REQUIRED") == "1" and not pilot_notebook_id:
        raise RuntimeError("Не задан ID пилотного блокнота")
    if pilot_notebook_id:
        matches = [p for p in projects if health.group_id(p) == args.group]
        if (args.group is None or len(matches) != 1
                or matches[0].get("notebook_id") != pilot_notebook_id
                or not nlm_on):
            raise RuntimeError("Пилотный group_id/notebook_id не совпадает с актуальным конфигом")

    blocked = {}
    if nlm_auth_mode == "master" and not args.dry_run and not args.ask:
        if not nlm_on:
            raise RuntimeError("NotebookLM disabled in current configuration")
        crm = inc.get("crm") or {}
        import load_notebooklm
        inventory = load_notebooklm.list_notebooks(with_source_counts=False)
        if not inventory and not load_notebooklm.session_status().get("ok"):
            health.report("session")
            raise RuntimeError("Не удалось проверить сессию NotebookLM")
        visible = {n["id"] for n in inventory}
        blocked = health.validate_targets(projects, crm, visible, load_notebooklm.can_read_notebook)
        if args.group and not any(health.group_id(p) == args.group for p in projects):
            raise RuntimeError("Группа не найдена в текущей конфигурации")

    # ── Ежемесячный дайджест: не трогает Bitrix24 вообще, только NotebookLM ──
    if args.digest:
        print("→ Ежемесячный дайджест проектов...")
        digest_projects = projects
        if args.group:
            digest_projects = [p for p in projects if health.group_id(p) == args.group]
            if not any((p.get("digest") or {}).get("enabled") for p in digest_projects):
                raise RuntimeError("Группа не найдена или дайджест отключён")

        import load_notebooklm
        # Дайджест подводит итог ЗАВЕРШИВШЕГОСЯ месяца, а крон стоит на 1 число:
        # datetime.now() в этот момент даёт уже новый месяц. Берём предыдущий —
        # первое число текущего минус день.
        _today = datetime.now(timezone.utc)
        month_str = (_today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        period_ru = _period_ru(month_str)
        digest_results = []
        overview_results = []
        digest_errors = []
        for proj in digest_projects:
            digest_cfg = proj.get("digest") or {}
            if not digest_cfg.get("enabled"):
                continue
            group_id = health.group_id(proj)
            if projects.index(proj) in blocked:
                digest_errors.append({"group_id": group_id, "error": blocked[projects.index(proj)]})
                continue
            nb_id = proj.get("notebook_id", "")
            nb_title = proj.get("notebook_name") or f"group {group_id}"
            project_type = proj.get("project_type", "client")
            question = (digest_cfg.get("question") or "").strip()
            if not nb_id or not question:
                print(f"  ⚠️  [{nb_title}] digest.enabled=true, но нет notebook_id/question — пропуск")
                digest_errors.append({"group_id": group_id, "name": nb_title, "error": "нет notebook_id/question"})
                continue
            # {month} в шаблоне → конкретный месяц. Без подстановки пришлось бы писать
            # «за последний месяц», а это для модели значит «последний, что видно
            # в источниках» — на неполных данных период уплывёт.
            question = question.replace("{month}", month_str)

            print(f"  → [{nb_title}] запрашиваю дайджест...")
            try:
                resp = load_notebooklm.ask_notebook(nb_id, question, timeout=360)
                md, n_secrets = _build_digest_markdown(nb_title, period_ru, question, resp)
                digest_results.append({
                    "group_id": group_id, "notebook_name": nb_title, "month": month_str,
                    "project_type": project_type, "period_ru": period_ru, "markdown": md,
                })
                secrets_note = f", замаскировано ПДн: {n_secrets}" if n_secrets else ""
                print(f"  ✅ [{nb_title}] дайджест получен ({len(md)} символов{secrets_note})")
            except Exception as e:
                print(f"  ❌ [{nb_title}] дайджест: {e}")
                digest_errors.append({"group_id": group_id, "name": nb_title, "error": str(e)})
                continue

            # Обзор нужен при точечном онбординге; общий месячный прогон не
            # повторяет 30 лишних вопросов и не упирается в лимит чата NotebookLM.
            if not args.group:
                continue
            print(f"  → [{nb_title}] запрашиваю обзор...")
            try:
                resp_ov = load_notebooklm.ask_notebook(nb_id, OVERVIEW_QUESTION, timeout=360)
                md_ov, n_secrets_ov = _build_overview_markdown(nb_title, resp_ov)
                overview_results.append({
                    "group_id": group_id, "notebook_name": nb_title,
                    "project_type": project_type, "markdown": md_ov,
                })
                secrets_note = f", замаскировано ПДн: {n_secrets_ov}" if n_secrets_ov else ""
                print(f"  ✅ [{nb_title}] обзор получен ({len(md_ov)} символов{secrets_note})")
            except Exception as e:
                print(f"  ❌ [{nb_title}] обзор: {e}")
                digest_errors.append({"group_id": group_id, "name": nb_title, "error": f"обзор: {e}"})

        # Аудит на хостинге — отдельно и НЕ критично для успеха AFFiNE-шага.
        if args.status_url and connector_token and digest_results:
            digest_url = args.status_url.replace("status.php", "digest.php")
            for d in digest_results:
                _post_digest(digest_url, connector_token, d)

        # Отдать результат следующему шагу job'а (AFFiNE-пуш, отдельный процесс).
        out_path = Path(out_dir) / "digest_payload.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps({"digests": digest_results, "overviews": overview_results},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  → digest_payload.json: {len(digest_results)} дайджестов, "
              f"{len(overview_results)} обзоров, {len(digest_errors)} ошибок ({out_path})")

        if nlm_session_url and connector_token:
            try:
                if load_notebooklm.session_status().get("ok"):
                    persist_nlm_session(nlm_session_url, connector_token)
            except Exception as e:
                print(f"  ⚠️  Проверка сессии перед сохранением не удалась ({e})")
        if digest_errors:
            raise RuntimeError("Дайджест не завершён для group_id: " +
                               ", ".join(str(e["group_id"]) for e in digest_errors))
        return

    # ── Интерактивный ask-запрос: ОДИН конкретный клик из вкладки проекта в Б24 ──
    # В отличие от --digest (проходит все digest.enabled=true проекты), это всегда
    # ровно один запрос — request_id/group_id/command_id пришли из репозиторного
    # dispatch'а, инициированного виджетом. Не трогает Bitrix24 вообще.
    if args.ask:
        print(f"→ Интерактивный ask-запрос {args.ask_request_id}...")
        import load_notebooklm
        result_url = (args.status_url or "").replace("status.php", "ask.php")
        payload: dict = {"action": "result", "request_id": args.ask_request_id,
                          "group_id": args.ask_group_id, "command_id": args.ask_command_id}
        try:
            proj = next((p for p in projects if int(p.get("group_id", 0)) == args.ask_group_id), None)
            if not proj or not proj.get("ask_enabled"):
                raise ValueError(f"проект group_id={args.ask_group_id} не подключён к интерактивным командам")
            nb_id = proj.get("notebook_id", "")
            nb_title = proj.get("notebook_name") or f"group {args.ask_group_id}"
            if not nb_id:
                raise ValueError(f"[{nb_title}] нет notebook_id")

            commands = (cfg.get("ask") or {}).get("commands") or []
            cmd = next((c for c in commands if c.get("id") == args.ask_command_id), None)
            if not cmd:
                raise ValueError(f"команда '{args.ask_command_id}' не найдена в конфиге ask.commands")
            question = (cmd.get("question") or "").strip()
            if not question:
                raise ValueError(f"у команды '{args.ask_command_id}' пустой question")

            print(f"  → [{nb_title}] запрашиваю «{cmd.get('label', args.ask_command_id)}»...")
            resp = load_notebooklm.ask_notebook(nb_id, question)
            md, n_secrets = _build_ask_markdown(nb_title, cmd.get("label", args.ask_command_id), resp)

            payload.update({"status": "done", "markdown": md, "redacted": n_secrets})
            print(f"  ✅ [{nb_title}] ответ получен ({len(md)} символов, замаскировано ПДн: {n_secrets})")
        except Exception as e:
            print(f"  ❌ ask-запрос {args.ask_request_id}: {e}")
            payload.update({"status": "error", "error": str(e)})

        if result_url and connector_token:
            _post_digest(result_url, connector_token, payload)
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2))

        if nlm_session_url and connector_token:
            try:
                if load_notebooklm.session_status().get("ok"):
                    persist_nlm_session(nlm_session_url, connector_token)
            except Exception as e:
                print(f"  ⚠️  Проверка сессии перед сохранением не удалась ({e})")
        return

    # ── Валидация ─────────────────────────────────────────────────────────────
    cfg_warnings = security.validate_config({**cfg, "webhook_url": webhook})
    for w in cfg_warnings:
        print(f"⚠️  {w}")
    if any(w.startswith("CRITICAL") for w in cfg_warnings):
        sys.exit(1)

    any_chats = any(p.get("chats") for p in projects)
    if nlm_on and any_chats:
        print("⚠️  ВНИМАНИЕ: чаты уходят в NotebookLM (Google, США).\n"
              "   Только для внутреннего использования АНИТ (152-ФЗ ст. 12).")

    security.harden_config_file(args.config)
    security.audit_run_start(cfg, "dry-run" if args.dry_run else "full")

    c = B24Client(webhook, timeout=180)
    print("Подключение к Bitrix24...")
    me = c.call("profile")
    print(f"Авторизован как: {me.get('NAME')} {me.get('LAST_NAME')}")

    if not args.skip_admin_check:
        try:
            security.require_admin(c, strict=True)
            print("✅ Права администратора подтверждены")
        except PermissionError as e:
            print(f"❌ {e}"); sys.exit(1)

    if args.bind:
        print("⚠️  event.bind недоступен для вебхуков. Используйте --poll.")
        return

    # ── --poll: проверить изменения по дате ───────────────────────────────────
    if args.poll:
        state_file = Path(cfg.get("state_file", "state/state.json"))
        last_run = None
        if state_file.exists():
            try:
                last_run = json.loads(state_file.read_text()).get("last_run")
            except Exception:
                pass
        if last_run:
            print(f"\n→ Проверка изменений с {last_run}")
            any_changed = False

            # Задачи
            for p in projects:
                gid = int(p["group_id"])
                try:
                    ch = list(c.call_list("tasks.task.list", {
                        "filter": {"GROUP_ID": gid, ">CHANGED_DATE": last_run},
                        "select": ["ID"],
                    }, result_key="tasks"))
                    if ch:
                        print(f"  Проект {gid} — задачи: {len(ch)} изменений")
                        any_changed = True
                except B24Error as e:
                    print(f"  Проект {gid}: ошибка проверки ({e}) → пересборка")
                    any_changed = True

            # CRM компании и контакты
            crm_chk = inc.get("crm", {})
            if crm_chk.get("enabled"):
                for crm_method, label in [("crm.company.list", "компании"),
                                           ("crm.contact.list", "контакты")]:
                    try:
                        ch = list(c.call_list(crm_method, {
                            "filter": {">DATE_MODIFY": last_run},
                            "select": ["ID"],
                        }))
                        if ch:
                            print(f"  CRM {label}: {len(ch)} изменений")
                            any_changed = True
                    except B24Error:
                        any_changed = True

            # Чаты — IM не имеет «изменён с даты X», пересобираем всегда
            if any_chats:
                print(f"  Чаты: всегда пересобираем (IM не поддерживает инкремент)")
                any_changed = True

            if not any_changed:
                print("  Изменений нет. Пересборка не нужна.")
                return
            print("  → полная пересборка")
        else:
            print("\n→ Первый запуск --poll: полная пересборка")

    secrets_grand_total = 0
    project_errors = []
    nlm_errors = []          # сбои загрузки в NotebookLM (по проектам)
    nlm_session_dead = False  # сессия NotebookLM истекла — дальше не пытаться

    # ── Проекты ───────────────────────────────────────────────────────────────
    for idx, proj in enumerate(projects):
        if args.crm_only:
            continue
        if args.group and health.group_id(proj) != args.group:
            continue
        if idx in blocked:
            gid = health.group_id(proj)
            print(f"Пропуск группы {gid}: {blocked[idx]}")
            nlm_errors.append({"group_id": gid, "name": f"group {gid}", "error": blocked[idx]})
            continue
        try:
            group_id   = int(proj["group_id"])
            group_name = _get_group_name(c, group_id)
            # Заголовок ноутбука: явное название из админ-панели имеет приоритет
            # над именем группы Б24; источники — per-project с фолбэком на include.
            nb_title = (proj.get("notebook_name") or "").strip() or group_name
            src      = proj.get("sources") or {}
            def _want(key):
                return src.get(key, inc.get(key, True))
            proj_dir   = str(Path(out_dir) / f"project_{group_id}")
            print(f"\n{'═'*50}")
            print(f"ПРОЕКТ: {group_name} (group_id={group_id})")

            docs = {}
            chat_messages_for_audio = []
            disk_binary_attachments = []

            if _want("tasks"):
                print("\n→ Задачи")
                tasks = extract_tasks_full(c, group_id)
                comments = extract_comments_bulk(c, [t["id"] for t in tasks]) if _want("task_comments") else None
                docs["tasks.md"] = build_tasks_doc(tasks, group_name, c, comments)

            if _want("group_chat"):
                print("\n→ Чат группы")
                dialog, messages = extract_group_chat(c, group_id)
                if dialog or messages:
                    docs["chat.md"] = build_chat_doc(dialog, messages, group_name)
                    chat_messages_for_audio = messages

            if _want("disk_files"):
                print("\n→ Файлы диска")
                files = extract_disk_files(c, group_id)
                if files:
                    disk_limit = int(proj.get("disk_files_limit", cfg.get("disk_files_limit", 15)))
                    text_docs, disk_binary_attachments, inline_sections = prepare_disk_attachments(
                        c, files, group_name, proj_dir, limit=disk_limit)
                    docs.update(text_docs)
                    docs["files.md"] = build_files_doc(files, group_name, inline_sections)

            _raw_chats = list(proj.get("chats") or [])
            _ol_ids = [str(ol["id"]) for ol in (proj.get("open_lines_data") or [])
                       if isinstance(ol, dict) and ol.get("id")]
            _seen = set(str(x) for x in _raw_chats)
            for chat_id in _raw_chats + [x for x in _ol_ids if x not in _seen]:
                print(f"\n→ Чат {chat_id}")
                messages = _get_chat_messages(c, chat_id)
                print(f"    Сообщений: {len(messages)}")
                if messages:
                    docs[f"chat_{chat_id}.md"] = build_specific_chat_doc(messages, chat_id, group_name)
                    chat_messages_for_audio.extend(messages)



            # ── Per-project CRM (точечно по ID компаний) ──────────────────────────
            # Новый формат: src["crm"] = {company_ids, contacts, deals, smart}.
            # Старый формат (crm_companies/crm_contacts/... = «выгрузить всё») больше
            # не поддерживается — CRM выгружается только если заданы company_ids.
            crm_src = src.get("crm")
            proj_company_ids = []
            if isinstance(crm_src, dict):
                proj_company_ids = [str(x) for x in (crm_src.get("company_ids") or []) if x]

            if proj_company_ids:
                print(f"\n→ CRM по компаниям: {', '.join(proj_company_ids)}")
                companies = extract_crm_companies(c, proj_company_ids)
                if companies:
                    docs["crm_companies.md"] = build_crm_companies_doc(companies)

                if crm_src.get("contacts"):
                    contacts = extract_crm_contacts_by_company(c, proj_company_ids)
                    if contacts:
                        docs["crm_contacts.md"] = build_crm_contacts_doc(contacts)

                if crm_src.get("deals"):
                    deals = extract_crm_deals(c, proj_company_ids)
                    if deals:
                        docs["crm_deals.md"] = build_crm_deals_doc(deals)

                if crm_src.get("smart"):
                    smart = extract_crm_smart(c, proj_company_ids)
                    if smart:
                        docs["crm_smart.md"] = build_crm_smart_doc(smart)

                if crm_src.get("timeline"):
                    company_names = {str(co["ID"]): (co.get("TITLE") or f"Компания #{co['ID']}")
                                      for co in companies} if companies else {}
                    entities = [{"type": "company", "id": cid,
                                 "name": company_names.get(str(cid), f"Компания #{cid}")}
                                for cid in proj_company_ids]
                    timeline_comments = extract_crm_timeline(c, entities)
                    timeline_activities = extract_crm_activities(c, entities)
                    if timeline_comments or timeline_activities:
                        docs["crm_timeline.md"] = build_crm_timeline_doc(
                            timeline_comments, timeline_activities)

            redacted, n_secrets = _redact_and_save(docs, proj_dir)
            secrets_grand_total += n_secrets
            security.audit_run_end(redacted, n_secrets)

            if not args.dry_run and nlm_on and nlm_session_dead:
                # Сессия NotebookLM уже подтверждённо истекла на одном из
                # предыдущих проектов — нет смысла молотить ×3 ретрая на
                # каждый оставшийся проект (это и есть те ~53 минуты впустую).
                # Б24-выгрузка/redact для этого проекта уже отработали.
                print(f"\n→ NotebookLM [{nb_title}]: пропуск — сессия истекла (см. выше)")
                nlm_errors.append({"group_id": group_id, "name": nb_title,
                                   "error": "сессия NotebookLM истекла — пропущено"})
            elif not args.dry_run and nlm_on:
                print(f"\n→ Загрузка в NotebookLM [{nb_title}]")
                try:
                    import load_notebooklm
                    nb_id = proj.get("notebook_id", "")
                    new_id = load_notebooklm.load_to_notebooklm(
                        proj_dir, nb_id, nb_title, list(redacted.keys()),
                        dedupe_mode=dedupe_mode)
                    if new_id and new_id != nb_id:
                        if group_id in shadow_groups:
                            raise RuntimeError("Refusing to replace a duplicated group binding")
                        proj["notebook_id"] = new_id
                        if args.config_url and connector_token:
                            try:
                                push_notebook_id_patch(args.config_url, connector_token,
                                                        "project", new_id, group_id=group_id)
                                print("  Конфиг обновлён на хостинге")
                            except Exception as e:
                                print(f"  ⚠️  Не удалось сохранить конфиг на хостинге ({e})")
                                nlm_errors.append({"group_id": group_id, "name": nb_title,
                                                   "error": "не удалось сохранить notebook_id"})
                        else:
                            save_config(cfg, args, connector_token)
                    print(f"✅ NotebookLM: https://notebooklm.google.com/notebook/{new_id}")
                    # Аудио из чата группы
                    if chat_messages_for_audio:
                        print("  → Аудиофайлы из чата группы")
                        audio_dir = str(Path(proj_dir) / "audio")
                        audio_list = download_audio_from_messages(chat_messages_for_audio, audio_dir)
                        if audio_list:
                            load_notebooklm.upload_files(new_id, audio_list)
                    if disk_binary_attachments:
                        print("  → Файлы диска as-is (PDF/изображения)")
                        load_notebooklm.upload_files(new_id, disk_binary_attachments)
                    # Персист сессии здесь НЕ нужен: непрерывный хук
                    # (load_notebooklm.SESSION_PERSIST_HOOK) уже зеркалирует
                    # storage_state на хостинг после каждого CLI-вызова, что
                    # покрывает и этот момент, и все промежуточные ротации.
                except Exception as e:
                    print(f"❌ NotebookLM: {e}")
                    # Ошибка загрузки в NotebookLM больше не «глотается» молча:
                    # раньше она только печаталась и НЕ влияла на статус прогона,
                    # из-за чего провал загрузки во все ноутбуки рапортовался как
                    # "ok". Теперь копим её в nlm_errors → статус partial/error.
                    nlm_errors.append({"group_id": group_id, "name": nb_title,
                                       "error": str(e)})
                    # Ошибка ПОХОЖА на истёкшую сессию — но один сбой на одном
                    # конкретном вызове (delete-by-title и т.п.) не обязательно
                    # означает, что сессия реально мертва: notebooklm-py заворачивает
                    # даже разовые/нетипичные сбои в общий "UNEXPECTED_ERROR" (см.
                    # error_handler.py — сырой ValueError из extract_csrf_from_html
                    # падает в generic except Exception, а не в типизированный
                    # AuthError). Раньше латчили nlm_session_dead по одному
                    # совпадению строки — это однажды похоронило 9 из 10 проектов
                    # при живой сессии (сессия продолжала ротироваться и после этого
                    # сбоя — видно по mtime storage_state — но остальные проекты уже
                    # были пропущены). Теперь ПЕРЕПРОВЕРЯЕМ реальным вызовом перед
                    # тем, как сдаваться на весь оставшийся прогон.
                    if any(m in str(e) for m in
                           ("Authentication expired", "UNEXPECTED_ERROR",
                            "notebooklm login", "accounts.google.com")):
                        import load_notebooklm
                        still_ok = False
                        try:
                            still_ok = load_notebooklm.session_status().get("ok", False)
                        except Exception:
                            pass
                        if still_ok:
                            print(f"  ℹ️  Похоже на auth-ошибку, но проверка "
                                  f"подтвердила: сессия жива — считаю разовым сбоем "
                                  f"проекта «{nb_title}», продолжаю с остальными")
                        else:
                            nlm_session_dead = True
                            print("  ⚠️  Сессия NotebookLM истекла (подтверждено "
                                  "проверкой) — остальные проекты пропущу, нужен "
                                  "свежий notebooklm login")
        except Exception as e:
            gid = int(proj.get("group_id", 0))
            gname = (proj.get("notebook_name") or "").strip() or f"group {gid}"
            print(f"\n❌ ПРОЕКТ {gname} (group_id={gid}): {e}")
            project_errors.append({"group_id": gid, "name": gname, "error": str(e)})
            continue

    # ── CRM (только при полном прогоне, не при --group) ───────────────────────
    crm_cfg = inc.get("crm", {})
    if args.group:
        crm_cfg = {}  # пропускаем CRM при синхронизации одного проекта
    elif len(projects) in blocked:
        nlm_errors.append({"group_id": 0, "name": "CRM", "error": blocked[len(projects)]})
        crm_cfg = {}
    if crm_cfg.get("enabled"):
        crm_dir = str(Path(out_dir) / "crm")
        crm_docs = {}
        print(f"\n{'═'*50}")
        print("CRM ДАННЫЕ")
        company_ids = crm_cfg.get("company_ids", [])
        contact_ids = crm_cfg.get("contact_ids", [])
        if company_ids:
            print("\n→ Компании")
            companies = extract_crm_companies(c, company_ids)
            if companies:
                crm_docs["crm_companies.md"] = build_crm_companies_doc(companies)
        if contact_ids:
            print("\n→ Контакты")
            contacts = extract_crm_contacts(c, contact_ids)
            if contacts:
                crm_docs["crm_contacts.md"] = build_crm_contacts_doc(contacts)
        if not company_ids and not contact_ids:
            print("  (нет выбранных сущностей — настройте company_ids/contact_ids)")

        if crm_cfg.get("timeline") and (company_ids or contact_ids):
            print("\n→ История активности (timeline)")
            company_names = {str(co["ID"]): (co.get("TITLE") or f"Компания #{co['ID']}")
                              for co in (companies if company_ids else [])}
            contact_names = {}
            for ct in (contacts if contact_ids else []):
                full = " ".join(p for p in [ct.get("LAST_NAME", ""), ct.get("NAME", "")] if p).strip()
                contact_names[str(ct["ID"])] = full or f"Контакт #{ct['ID']}"
            entities = (
                [{"type": "company", "id": cid, "name": company_names.get(str(cid), f"Компания #{cid}")}
                 for cid in company_ids] +
                [{"type": "contact", "id": cid, "name": contact_names.get(str(cid), f"Контакт #{cid}")}
                 for cid in contact_ids]
            )
            timeline_comments = extract_crm_timeline(c, entities)
            timeline_activities = extract_crm_activities(c, entities)
            if timeline_comments or timeline_activities:
                crm_docs["crm_timeline.md"] = build_crm_timeline_doc(timeline_comments, timeline_activities)
        if crm_docs:
            redacted_crm, n_sec = _redact_and_save(crm_docs, crm_dir)
            secrets_grand_total += n_sec
            security.audit_run_end(redacted_crm, n_sec)
            if not args.dry_run and nlm_on:
                print("\n→ Загрузка CRM в NotebookLM")
                try:
                    import load_notebooklm
                    nb_id = crm_cfg.get("notebook_id", "")
                    new_id = load_notebooklm.load_to_notebooklm(
                        crm_dir, nb_id, "CRM АНИТ", list(redacted_crm.keys()),
                        dedupe_mode=dedupe_mode)
                    if new_id and new_id != nb_id:
                        cfg["include"]["crm"]["notebook_id"] = new_id
                        if args.config_url and connector_token:
                            try:
                                push_notebook_id_patch(args.config_url, connector_token,
                                                        "crm", new_id)
                                print("  Конфиг обновлён на хостинге")
                            except Exception as e:
                                print(f"  ⚠️  Не удалось сохранить конфиг на хостинге ({e})")
                                nlm_errors.append({"group_id": 0, "name": "CRM АНИТ",
                                                   "error": "не удалось сохранить notebook_id"})
                        else:
                            save_config(cfg, args, connector_token)
                    print(f"✅ NotebookLM CRM: https://notebooklm.google.com/notebook/{new_id}")
                except Exception as e:
                    print(f"❌ NotebookLM CRM: {e}")
                    nlm_errors.append({"group_id": 0, "name": "CRM АНИТ",
                                       "error": str(e)})

    # ── Сохраняем last_run ────────────────────────────────────────────────────
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    state_file = Path(cfg.get("state_file", "state/state.json"))
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"last_run": now_iso}, ensure_ascii=False))

    elapsed = round(time.time() - _run_start, 1)

    # ── POST статуса на хостинг ───────────────────────────────────────────────
    status_post_ok = True
    if args.status_url and connector_token:
        # Статус прогона учитывает и падения проектов (project_errors), и сбои
        # загрузки в NotebookLM (nlm_errors). Истёкшая сессия NotebookLM —
        # это "error" (ничего не залилось, нужно вмешательство: notebooklm
        # login). Прочие частичные сбои — "partial". Полностью чисто — "ok".
        all_errors = project_errors + nlm_errors
        if nlm_session_dead:
            run_status = "error"
        elif all_errors:
            run_status = "partial"
        else:
            run_status = "ok"
        payload = {
            "ts":             now_iso,
            "mode":           "dry-run" if args.dry_run else ("poll" if args.poll else "full"),
            "status":         run_status,
            "secrets_found":  secrets_grand_total,
            "elapsed_sec":    elapsed,
            "group":          args.group,
            "partial_errors": all_errors,
        }
        if nlm_session_dead:
            payload["error"] = ("Сессия NotebookLM истекла — источники не "
                                "загружены. Нужен свежий notebooklm login "
                                "и обновление секрета NLM_STORAGE_STATE.")
        # Снимок NotebookLM: статус сессии + число источников по ИЗВЕСТНЫМ
        # ноутбукам проектов (не весь аккаунт NotebookLM — там могут быть
        # десятки посторонних личных ноутбуков, и опрос каждого из них по
        # отдельности медленно/ненадёжно на ограниченном по времени прогоне).
        if nlm_on:
            try:
                import load_notebooklm
                payload["nlm_session"] = load_notebooklm.session_status()
                # При matrix-параллелизации (--group/--crm-only) каждый job знает
                # только про свой проект из cfg, снятого в начале ЭТОГО прогона —
                # notebook_id, только что сохранённые СОСЕДНИМИ параллельными
                # job'ами, в нём ещё не отражены. Поэтому перечитываем актуальный
                # конфиг с хостинга прямо перед снимком (GET дешёвый и безопасный,
                # в отличие от полной перезаписи).
                snapshot_cfg = cfg
                if args.config_url and connector_token:
                    try:
                        snapshot_cfg = fetch_remote_config(args.config_url, connector_token)
                    except Exception as e:
                        print(f"  ⚠️  Не удалось перечитать конфиг для снимка ({e}), использую локальный")
                known_notebooks = [
                    {"id": p.get("notebook_id"), "name": (p.get("notebook_name") or "").strip()
                                                          or _get_group_name(c, int(p["group_id"]))}
                    for p in snapshot_cfg.get("projects", []) if p.get("notebook_id")
                ]
                crm_nb_id = snapshot_cfg.get("include", {}).get("crm", {}).get("notebook_id")
                if crm_nb_id:
                    known_notebooks.append({"id": crm_nb_id, "name": "CRM АНИТ"})
                if nlm_session_dead or not payload["nlm_session"].get("ok"):
                    # Сессия уже подтверждённо мертва — не тратить время на N
                    # обречённых CLI-вызовов подряд (каждый всё равно вернёт
                    # ошибку). Честно сообщаем "не удалось узнать" (None),
                    # а не ложный "0 источников" — реальный контент, залитый
                    # в прошлых успешных прогонах, никуда не делся.
                    payload["notebooks"] = [
                        {"id": nb["id"], "name": nb["name"], "sources": None}
                        for nb in known_notebooks
                    ]
                else:
                    payload["notebooks"] = load_notebooklm.project_notebooks_snapshot(known_notebooks)
            except Exception as e:
                print(f"  ⚠️  Снимок NotebookLM не собран: {e}")
        if nlm_auth_mode == "master" and nlm_on and not args.dry_run:
            if not payload.get("nlm_session", {}).get("ok"):
                nlm_session_dead = True
                payload.update(status="error", error="Проверка сессии служебного аккаунта не прошла")
            elif not payload.get("notebooks") or any(n.get("sources") is None for n in payload["notebooks"]):
                nlm_errors.append({"group_id": 0, "error": "Не удалось проверить источники"})
                payload.update(status="partial", partial_errors=project_errors + nlm_errors)
        print(f"\n→ Отправляю статус на {args.status_url} ...")
        status_post_ok = post_run_status(args.status_url, connector_token, payload)

    # ── Сохранить ротированную сессию NotebookLM обратно на хостинг ───────────
    # Только на реальном (не dry-run) прогоне и только если сессия жива — иначе
    # затрём последнюю живую копию мусором мёртвого токена. Это и есть механизм
    # самообновления: keepalive ротировал cookie за время прогона, сохраняем
    # свежий storage_state, следующий часовой прогон возьмёт его.
    if (nlm_session_url and connector_token and nlm_on and not args.dry_run
            and not nlm_session_dead):
        try:
            import load_notebooklm
            if load_notebooklm.session_status().get("ok"):
                persist_nlm_session(nlm_session_url, connector_token)
            else:
                print("  ⚠️  Сессия NotebookLM не подтверждена живой — не сохраняю на хостинг")
            # Итог непрерывного зеркалирования за прогон (хук в load_notebooklm._run).
            print(f"  ℹ️  Сессия NotebookLM зеркалировалась на хостинг "
                  f"{load_notebooklm.session_persist_count} раз(а) за прогон")
        except Exception as e:
            print(f"  ⚠️  Проверка сессии перед сохранением не удалась ({e}) — не сохраняю")

    if args.dry_run:
        print(f"\n[dry-run] Готово. Секретов замаскировано: {secrets_grand_total}. Время: {elapsed}s")
        return

    if nlm_session_dead or project_errors or nlm_errors or not status_post_ok:
        errors = project_errors + nlm_errors
        if blocked:
            health.report("bindings")
        elif nlm_session_dead:
            health.report("session")
        elif errors and all(health.temporary_error(e["error"]) for e in errors):
            health.report("network")
        else:
            health.report("partial" if errors else "delivery")
        sys.exit(1)

    print(f"\n{'═'*50}")
    print(f"✅ Всё готово. Секретов замаскировано: {secrets_grand_total}. Время: {elapsed}s")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as _exc:
        if health.temporary_error(_exc):
            health.report("network")
        # Попытка отправить статус ошибки на хостинг, если --status-url задан
        import traceback
        traceback.print_exc()
        import sys as _sys
        _args = _sys.argv
        _status_url = ""
        _token = ""
        for _i, _a in enumerate(_args):
            if _a == "--status-url" and _i + 1 < len(_args):
                _status_url = _args[_i + 1]
            if _a == "--connector-token" and _i + 1 < len(_args):
                _token = _args[_i + 1]
        _token = _token or os.environ.get("CONNECTOR_TOKEN", "")
        if _status_url and _token and "--digest" not in _args:
            post_run_status(_status_url, _token, {
                "ts":     datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                "mode":   "unknown",
                "status": "error",
                "error":  str(_exc),
            })
        sys.exit(1)
