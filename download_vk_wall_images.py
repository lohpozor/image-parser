from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

import requests
import vk_api
from dotenv import load_dotenv
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import RequestException
from tqdm import tqdm
from vk_api.exceptions import ApiError

# Корень проекта (рядом со скриптом ищем .env)
_PROJECT_DIR = Path(__file__).resolve().parent


def _float_from_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return float(raw)


def _str_from_env(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip()


def load_config() -> dict[str, Any]:
    """
    Загружает .env из каталога проекта и собирает настройки из переменных окружения.
    """
    load_dotenv(_PROJECT_DIR / ".env", override=False)

    vk_token = _str_from_env("VK_TOKEN", "")
    wall_url = _str_from_env("VK_WALL_URL", "")
    owner_id_raw = _str_from_env("VK_OWNER_ID", "")
    output_dir_str = _str_from_env("VK_OUTPUT_DIR", "")
    # По умолчанию — как в исходной постановке задачи
    output_dir = Path(output_dir_str or "vk_images").expanduser()
    if not output_dir.is_absolute():
        output_dir = (_PROJECT_DIR / output_dir).resolve()

    api_sleep = _float_from_env("VK_API_SLEEP_SECONDS", 0.34)
    download_sleep = _float_from_env("VK_DOWNLOAD_SLEEP_SECONDS", 0.05)
    api_version = _str_from_env("VK_API_VERSION", "5.131")

    owner_id: Optional[int] = None
    if owner_id_raw:
        try:
            owner_id = int(owner_id_raw)
        except ValueError as e:
            raise ValueError(
                "VK_OWNER_ID должен быть целым числом (для сообщества — отрицательным)."
            ) from e

    return {
        "vk_token": vk_token,
        "wall_url": wall_url,
        "owner_id": owner_id,
        "output_dir": output_dir,
        "api_sleep": api_sleep,
        "download_sleep": download_sleep,
        "api_version": api_version,
    }


def extract_domain(url_or_domain: str) -> str:
    """
    Достаём домен (screen name) из URL вида https://vk.com/xxxx или просто 'xxxx'.
    """
    s = url_or_domain.strip()
    s = re.sub(r"^https?://", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^vk\.com/", "", s, flags=re.IGNORECASE)
    s = s.strip("/")
    return s


def resolve_owner_id(vk: Any, domain: str) -> int:
    """
    Преобразуем screen name в owner_id для wall.get.
    Для сообщества owner_id отрицательный: -group_id.
    """
    r = vk.utils.resolveScreenName(screen_name=domain)
    if not r or "type" not in r or "object_id" not in r:
        raise RuntimeError(
            f"Не удалось разрешить screen name '{domain}'. Проверьте VK_WALL_URL."
        )

    obj_type = r["type"]
    obj_id = int(r["object_id"])

    # group / page / event / public — у сообществ owner_id отрицательный
    if obj_type in {"group", "page", "event", "public"}:
        return -obj_id
    if obj_type == "user":
        return obj_id

    raise RuntimeError(f"Неизвестный type='{obj_type}' для screen name '{domain}'.")


def pick_best_photo_url(photo: Dict[str, Any]) -> Optional[str]:
    """
    Выбираем ссылку на фото максимального разрешения.
    Обычно последний элемент sizes — самый большой, но надёжнее выбирать по площади.
    """
    sizes = photo.get("sizes") or []
    if not sizes:
        return None

    def area(s: Dict[str, Any]) -> int:
        return int(s.get("width") or 0) * int(s.get("height") or 0)

    best = max(sizes, key=area)
    return best.get("url")


def iter_wall_posts(
    vk: Any,
    owner_id: int,
    batch_size: int = 100,
    api_sleep_seconds: float = 0.34,
) -> Iterable[Dict[str, Any]]:
    """
    Итерируемся по всей стене через wall.get с offset, обходя лимит 100 постов за запрос.
    """
    offset = 0
    total: Optional[int] = None

    while True:
        try:
            resp = vk.wall.get(owner_id=owner_id, count=batch_size, offset=offset)
        except ApiError as e:
            raise RuntimeError(f"Ошибка VK API при wall.get (offset={offset}): {e}") from e

        if total is None:
            total = int(resp.get("count") or 0)

        items = resp.get("items") or []
        if not items:
            break

        for post in items:
            yield post

        offset += len(items)
        if total and offset >= total:
            break

        time.sleep(api_sleep_seconds)


def download_file(url: str, target_path: Path, timeout_s: int = 30) -> None:
    """Скачиваем файл по URL в target_path (через временный файл)."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + ".part")

    with requests.get(url, stream=True, timeout=timeout_s) as r:
        r.raise_for_status()
        with open(tmp_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)

    os.replace(tmp_path, target_path)


def main() -> int:
    try:
        cfg = load_config()
    except ValueError as e:
        print(f"Ошибка конфигурации: {e}")
        return 6

    vk_token = cfg["vk_token"]
    if not vk_token:
        print(
            "Ошибка: не задан VK_TOKEN. Создайте файл .env по образцу .env.example "
            "и укажите токен."
        )
        return 2

    owner_id_opt: Optional[int] = cfg["owner_id"]
    wall_url: str = cfg["wall_url"]
    if owner_id_opt is None and not wall_url:
        print(
            "Ошибка: укажите в .env либо VK_WALL_URL (ссылка или short name), "
            "либо VK_OWNER_ID (числовой owner_id стены)."
        )
        return 7

    output_dir: Path = cfg["output_dir"]
    api_sleep: float = cfg["api_sleep"]
    download_sleep: float = cfg["download_sleep"]
    api_version: str = cfg["api_version"]

    vk_session = vk_api.VkApi(token=vk_token, api_version=api_version)
    vk = vk_session.get_api()

    if owner_id_opt is not None:
        owner_id = owner_id_opt
    else:
        domain = extract_domain(wall_url)
        try:
            owner_id = resolve_owner_id(vk, domain)
        except Exception as e:
            print(f"Ошибка разрешения сообщества: {e}")
            return 3

    output_dir.mkdir(parents=True, exist_ok=True)

    # Общее число постов для прогресс-бара
    try:
        first = vk.wall.get(owner_id=owner_id, count=1, offset=0)
        total_posts = int(first.get("count") or 0)
    except ApiError as e:
        print(f"Ошибка VK API при первичном wall.get: {e}")
        return 4

    downloaded = 0
    skipped = 0
    errors = 0

    pbar = tqdm(total=total_posts, desc="Посты", unit="post")

    try:
        for post in iter_wall_posts(
            vk, owner_id=owner_id, batch_size=100, api_sleep_seconds=api_sleep
        ):
            attachments = post.get("attachments") or []

            for att in attachments:
                if (att or {}).get("type") != "photo":
                    continue

                photo = (att or {}).get("photo") or {}
                photo_id = photo.get("id")
                photo_owner_id = photo.get("owner_id")

                if photo_id is None or photo_owner_id is None:
                    continue

                url = pick_best_photo_url(photo)
                if not url:
                    continue

                filename = f"photo_{photo_id}_{photo_owner_id}.jpg"
                target_path = output_dir / filename

                if target_path.exists():
                    skipped += 1
                    continue

                try:
                    download_file(url, target_path)
                    downloaded += 1
                except (RequestsConnectionError, RequestException) as e:
                    errors += 1
                    print(f"\nОшибка скачивания {url}: {e}")
                finally:
                    time.sleep(download_sleep)

            pbar.update(1)
            pbar.set_postfix({"скачано": downloaded, "пропущено": skipped, "ошибок": errors})

    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
        return 130
    except ApiError as e:
        print(f"\nОшибка VK API: {e}")
        return 5
    finally:
        pbar.close()

    print(f"\nГотово. Скачано: {downloaded}, пропущено (дубликаты): {skipped}, ошибок: {errors}")
    print(f"Папка: {output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
