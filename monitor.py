from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urljoin

from dotenv import load_dotenv
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright


def _force_utf8_output() -> None:
    """Evita UnicodeEncodeError en consolas Windows con encoding cp1252."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


_force_utf8_output()


def _positive_int(env_name: str, default: int) -> int:
    """Lee un entero positivo del entorno con un valor por defecto seguro."""
    raw = os.getenv(env_name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return value if value > 0 else default


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

STORE_URL = os.getenv("STORE_URL", "").strip()
PRODUCT_LINK_SELECTOR = "a[href*='/producto/']"
KEYWORD = "NAVIDAD"

CHECK_INTERVAL = _positive_int("CHECK_INTERVAL_SECONDS", 60)
INACTIVE_INTERVAL = _positive_int("INACTIVE_CHECK_SECONDS", 60)
PAGE_TIMEOUT = _positive_int("PAGE_TIMEOUT_MS", 30_000)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
# Si se define, el set se guarda en JSON para conservarlo entre ejecuciones
# (necesario en GitHub Actions, donde cada corrida es un proceso nuevo).
STATE_FILE = os.getenv("MONITOR_STATE_FILE", "").strip()

# Registro en memoria de URLs ya alertadas (se reinicia al reiniciar el script).
notified_urls: set[str] = set()


def load_notified() -> None:
    if not STATE_FILE:
        return
    path = Path(STATE_FILE)
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            notified_urls.update(str(url) for url in data)
    except (OSError, ValueError) as exc:
        print(f"[{timestamp()}]⚠ No se pudo leer {STATE_FILE}: {exc}", flush=True)


def save_notified() -> None:
    if not STATE_FILE:
        return
    try:
        Path(STATE_FILE).write_text(
            json.dumps(sorted(notified_urls), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"[{timestamp()}]⚠ No se pudo guardar {STATE_FILE}: {exc}", flush=True)


PRICE_RE = re.compile(r"\$\s*([\d][\d.,]*(?:\s\d[\d.,]*)*)")
SORT_RE = re.compile(r"menor\s+precio", re.IGNORECASE)


def timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# Último día en que el monitor puede funcionar. Pasada esa fecha se detiene.
SEASON_END_DATE = date(2026, 12, 31)


def is_after_monitoring_season(today: date | None = None) -> bool:
    """True cuando ya pasó el 31/12/2026: no se reanuda nunca más."""
    today = today or date.today()
    return today > SEASON_END_DATE


def is_monitoring_season(today: date | None = None) -> bool:
    """True sólo entre el 7 y el 31 de diciembre de 2026 (inclusive)."""
    today = today or date.today()
    return today <= SEASON_END_DATE and today.month == 12 and 7 <= today.day <= 31


def normalize_number(value: str) -> Decimal | None:
    """Normaliza un número con formato argentino a Decimal.

    '$ 1.299,00' -> 1299.00 ; '$1.000' -> 1000 ; '$1,00' -> 1.00
    """
    value = re.sub(r"[^\d.,]", "", value)
    if not value:
        return None
    if "," in value:
        value = value.replace(".", "").replace(",", ".")
    else:
        parts = value.split(".")
        # Punto usado como separador de miles (1.299) y no como decimal (1.00).
        if len(parts) > 2 or (len(parts) == 2 and len(parts[-1]) == 3 and parts[0]):
            value = value.replace(".", "")
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def parse_prices(text: str) -> list[dict]:
    """Extrae todos los precios ($ normales y $ contado) presentes en el texto."""
    prices: list[dict] = []
    for match in PRICE_RE.finditer(text):
        compact = re.sub(r"\s+", "", match.group(1))
        normalized = normalize_number(compact)
        context = text[
            max(0, match.start() - 40) : min(len(text), match.end() + 25)
        ].lower()
        prices.append(
            {
                "raw": f"${compact}",
                "normalized": normalized,
                "exact_one": compact == "1" or normalized == Decimal("1"),
                "contado": "contado" in context,
            }
        )
    return prices


def first_line(text: str) -> str:
    for line in text.splitlines():
        line = " ".join(line.split())
        if line:
            return line[:140]
    return "(Sin título)"


def analyze_card(text: str) -> dict | None:
    """Devuelve los datos de la oferta si hay coincidencia, si no, None."""
    prices = parse_prices(text)
    has_keyword = KEYWORD in text.upper()
    ones = [price for price in prices if price["exact_one"]]

    if not has_keyword and not ones:
        return None

    reasons = []
    if has_keyword:
        reasons.append(f'palabra "{KEYWORD}"')
    if ones:
        reasons.append("precio $1")

    if ones:
        price = ones[0]
        price_text = f'{price["raw"]} (precio contado)' if price["contado"] else price["raw"]
    elif prices:
        price_text = prices[0]["raw"]
    else:
        price_text = "Sin precio visible"

    return {
        "title": first_line(text),
        "price": price_text,
        "reason": " + ".join(reasons),
    }


async def try_sort_by_lowest_price(page) -> bool:
    """Hace clic en 'Menor precio' si está visible. Devuelve si lo logró."""
    candidates = [
        page.get_by_role("button", name=SORT_RE),
        page.get_by_role("link", name=SORT_RE),
        page.get_by_role("option", name=SORT_RE),
        page.locator("text=/menor\\s+precio/i"),
    ]

    for locator in candidates:
        try:
            if await locator.count() and await locator.first.is_visible():
                await locator.first.click(timeout=5_000)
                await page.wait_for_timeout(2_000)
                return True
        except PlaywrightError:
            continue

    # Algunos themes usan un <select> nativo en lugar de botones.
    try:
        selects = page.locator("select")
        for index in range(await selects.count()):
            select = selects.nth(index)
            for option in await select.locator("option").all_text_contents():
                label = option.strip()
                if SORT_RE.search(label):
                    await select.select_option(label=label, timeout=5_000)
                    await page.wait_for_timeout(2_000)
                    return True
    except PlaywrightError:
        pass

    return False


def telegram_message(product: dict, url: str, when: str) -> str:
    return (
        "<b>🚨 Nueva oferta detectada</b>\n\n"
        f"<b>Título:</b> {html.escape(product['title'])}\n"
        f"<b>Precio:</b> {html.escape(product['price'])}\n"
        f"<b>Motivo:</b> {html.escape(product['reason'])}\n"
        f"<b>Hora:</b> {html.escape(when)}\n"
        f'<a href="{html.escape(url, quote=True)}">Ver producto</a>'
    )


def telegram_api(method: str, payload: dict | None = None) -> dict:
    """Llama a la Bot API y devuelve el campo 'result'."""
    endpoint = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    request = urllib.request.Request(endpoint, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("description", "")
        except Exception:
            detail = ""
        hint = ""
        if "can't send messages to the bot" in detail:
            hint = (
                " | TELEGRAM_CHAT_ID parece ser el ID del bot: "
                "usá tu ID de usuario (chat.id de getUpdates)."
            )
        elif "chat not found" in detail:
            hint = " | Revisá TELEGRAM_CHAT_ID: debe ser el chat.id de getUpdates."
        raise RuntimeError(f"Telegram HTTP {exc.code}: {detail or exc.reason}{hint}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Sin conexión con Telegram: {exc.reason}") from exc
    if not body.get("ok"):
        raise RuntimeError(
            f"Telegram rechazó {method}: {body.get('description', body)}"
        )
    return body["result"]


def send_telegram(message: str) -> None:
    """Envía un mensaje a Telegram. Bloqueante: llamar desde un hilo."""
    telegram_api(
        "sendMessage",
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
    )


async def handle_match(product: dict, url: str) -> None:
    if url in notified_urls:
        return
    notified_urls.add(url)
    save_notified()

    when = timestamp()
    print(f"\n[{when}] 🚨 OFERTA DETECTADA")
    print(f"  Título : {product['title']}")
    print(f"  Precio : {product['price']}")
    print(f"  Motivo : {product['reason']}")
    print(f"  Link   : {url}\n", flush=True)

    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        try:
            await asyncio.to_thread(send_telegram, telegram_message(product, url, when))
        except Exception as exc:  # no debe detener el monitoreo
            print(f"[{timestamp()}] ⚠ Error al notificar por Telegram: {exc}", flush=True)


async def check_once() -> None:
    """Abre el navegador, revisa las tarjetas y cierra el navegador."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            page = await browser.new_page(locale="es-AR", viewport={"width": 1280, "height": 900})
            page.set_default_timeout(PAGE_TIMEOUT)
            await page.goto(STORE_URL, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT)
            # Dar tiempo a Next.js a hidratar y renderizar las tarjetas.
            await page.wait_for_timeout(1_500)

            sorted_ok = await try_sort_by_lowest_price(page)
            if not sorted_ok:
                print(f"[{timestamp()}]ℹ No se encontró/ no se pudo clickear 'Menor precio'.", flush=True)

            cards = page.locator(PRODUCT_LINK_SELECTOR)
            total = await cards.count()
            matches = 0

            for index in range(total):
                card = cards.nth(index)
                try:
                    if not await card.is_visible():
                        continue
                    text = (await card.inner_text() or "").strip()
                    if not text:
                        text = (await card.text_content() or "").strip()
                    href = await card.get_attribute("href") or ""
                    if not text or not href:
                        continue
                    url = urljoin(STORE_URL, href)
                    product = analyze_card(text)
                    if product:
                        matches += 1
                        await handle_match(product, url)
                except PlaywrightError as exc:
                    print(f"[{timestamp()}]⚠ Error leyendo tarjeta #{index}: {exc}", flush=True)

            print(
                f"[{timestamp()}] ✓ Revisión terminada: {total} tarjetas, {matches} coincidencias.",
                flush=True,
            )
        finally:
            await browser.close()


async def run(force: bool = False, once: bool = False) -> None:
    load_notified()
    telegram_on = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)
    print(f"[{timestamp()}] Monitor iniciado. Intervalo: {CHECK_INTERVAL}s.", flush=True)
    print(f"[{timestamp()}] Telegram: {'activado' if telegram_on else 'desactivado'}.", flush=True)

    while True:
        if not force and is_after_monitoring_season():
            print(
                f"[{timestamp()}] 🛑 Temporada finalizada el "
                f"{SEASON_END_DATE.isoformat()}. El monitor se detiene definitivamente.",
                flush=True,
            )
            return

        if not force and not is_monitoring_season():
            print(
                f"[{timestamp()}] ⏸ Fuera del período activo (7 al 31 de diciembre). "
                "No se realizan peticiones a la web.",
                flush=True,
            )
            if once:
                return
            await asyncio.sleep(INACTIVE_INTERVAL)
            continue

        try:
            await check_once()
        except Exception as exc:  # red, timeouts, errores de Playwright, etc.
            print(
                f"[{timestamp()}] ⚠ Error en la revisión ({type(exc).__name__}): {exc}",
                flush=True,
            )
        finally:
            save_notified()

        if once:
            return
        await asyncio.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Monitor de ofertas de xxxxxxxx.com")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Forzar la revisión aunque estemos fuera del 7 al 31 de diciembre (para pruebas).",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Enviar un mensaje de prueba a Telegram y salir sin iniciar el monitoreo.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Hacer una sola revisión y salir (ideal para GitHub Actions).",
    )
    args = parser.parse_args()

    if args.test_telegram:
        if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
            print(
                "✗ Faltan credenciales: completá TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID en .env.",
                flush=True,
            )
            sys.exit(1)
        try:
            me = telegram_api("getMe")
            print(f"✓ Token válido: @{me.get('username', '?')}", flush=True)
            send_telegram("✅ Prueba del monitor de ofertas: Telegram conectado correctamente.")
        except Exception as exc:
            print(f"✗ No se pudo enviar el mensaje: {exc}", flush=True)
            sys.exit(1)
        print("✓ Mensaje de prueba enviado a Telegram.", flush=True)
        sys.exit(0)

    try:
        asyncio.run(run(force=args.force, once=args.once))
    except KeyboardInterrupt:
        print("\nMonitor detenido por el usuario.", flush=True)
        sys.exit(0)
