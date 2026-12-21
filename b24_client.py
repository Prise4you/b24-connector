"""
Тонкий клиент Bitrix24 REST поверх входящего вебхука.
Только чтение для коннектора знаний. Повторное использование соединений (httpx).
"""
import time
import httpx
import urllib.parse
from typing import Any, Iterator, Optional


class B24Error(Exception):
    pass


class B24Client:
    def __init__(self, webhook_url: str, *, pause: float = 0.4, timeout: int = 30):
        # webhook_url вида https://<portal>.bitrix24.ru/rest/<uid>/<token>/
        self.base = webhook_url.rstrip("/") + "/"
        self.pause = pause          # антифлуд: B24 ~2 запроса/сек
        self.timeout = timeout

        self.client = httpx.Client(headers={"Accept-Encoding": "gzip"},
                                   limits=httpx.Limits(keepalive_expiry=30))

    def _page(self, method, params):
        # Only retry reads. Never include a webhook URL or response body in errors.
        deadline = time.monotonic() + min(self.timeout, 90)
        reason = "timeout"
        for attempt in range(3):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                response = self.client.post(self.base + method + ".json", json=params,
                                            timeout=min(remaining, 25))
                if response.status_code not in (429, 500, 502, 503, 504):
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict) or "error" in payload or "result" not in payload:
                        code = payload.get("error") if isinstance(payload, dict) else None
                        raise B24Error(f"{method}: {code or 'invalid response'}")
                    time.sleep(self.pause)
                    return payload
                reason = f"HTTP Error {response.status_code}"
            except httpx.HTTPStatusError as exc:
                raise B24Error(f"{method}: HTTP {exc.response.status_code}") from None
            except (httpx.TransportError, ValueError, httpx.DecodingError) as exc:
                reason = type(exc).__name__
            print(f"B24 {method} attempt {attempt+1}: {reason}")
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
        raise B24Error(f"{method}: {reason}")

    def call(self, method: str, params: Optional[dict] = None) -> Any:
        return self._page(method, params or {})["result"]

    def batch(self, commands: dict, halt: int = 0) -> dict:
        """
        Пакетный вызов: до 50 команд за один HTTP-запрос.
        commands — {ключ: (method, params)} или {ключ: "method?query"}.
        Возвращает {ключ: result} (только успешные; ошибки в result_error).
        """
        cmd_payload = {}
        for key, val in commands.items():
            if isinstance(val, tuple):
                method, params = val
                query = urllib.parse.urlencode(self._flatten(params or {}))
                cmd_payload[key] = f"{method}?{query}"
            else:
                cmd_payload[key] = val
        result = self.call("batch", {"halt": halt, "cmd": cmd_payload})
        return result or {}

    @staticmethod
    def _flatten(d, parent=""):
        """Преобразовать вложенный dict/list в плоские ключи для query-строки batch."""
        items = []
        if isinstance(d, dict):
            for k, v in d.items():
                key = f"{parent}[{k}]" if parent else str(k)
                items.extend(B24Client._flatten(v, key))
        elif isinstance(d, (list, tuple)):
            for i, v in enumerate(d):
                key = f"{parent}[{i}]"
                items.extend(B24Client._flatten(v, key))
        else:
            items.append((parent, d))
        return items

    def call_list(self, method: str, params: Optional[dict] = None,
                  *, result_key: Optional[str] = None) -> Iterator[dict]:
        """
        Постраничный обход list-методов (start/next).
        result_key — если result обёрнут (напр. tasks.task.list → result['tasks']).
        Отдаёт элементы по одному.
        """
        params = dict(params or {})
        start = 0
        while True:
            params["start"] = start
            payload = self._page(method, params)
            result = payload.get("result")
            items = result[result_key] if result_key and isinstance(result, dict) else result
            if not items:
                break
            for it in items:
                yield it

            nxt = payload.get("next")
            if nxt is None:
                break
            if int(nxt) <= int(start):
                raise B24Error(f"{method}: repeated page")
            start = nxt


if __name__ == "__main__":
    # Быстрая проверка доступа: python b24_client.py <webhook_url>
    import sys
    if len(sys.argv) < 2:
        print("usage: python b24_client.py <webhook_url>")
        sys.exit(1)
    c = B24Client(sys.argv[1])
    me = c.call("profile")
    print("OK, авторизован как:", me.get("NAME"), me.get("LAST_NAME"), "ID", me.get("ID"))
