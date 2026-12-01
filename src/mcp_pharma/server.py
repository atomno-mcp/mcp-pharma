"""FastMCP entrypoint для atomno-mcp-pharma (тонкий клиент).

Тулы проксируют к hosted-бэкенду. ГРЛС и предельные цены ЖНВЛП — из
официальной суточной выгрузки Минздрава. Письма о сериях — из выгрузки
Росздравнадзора. Текста инструкции в выгрузке ГРЛС нет. Это не медицинский совет.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import logging
import os
from typing import Annotated, Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__
from .client import PharmaClient
from .config import Settings
from .errors import BackendError, PharmaError

logger = logging.getLogger("mcp_pharma")

_SUPPORTED_TRANSPORTS = ("stdio", "http", "sse", "streamable-http")
_DEFAULT_TRANSPORT = "stdio"
_DEFAULT_HTTP_HOST = "127.0.0.1"
_DEFAULT_HTTP_PORT = 8000
_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

DISCLAIMER = "Это справка из государственного реестра, а не медицинский совет."

mcp: FastMCP = FastMCP(
    name="atomno-mcp-pharma",
    instructions=(
        "Поиск по названию или МНН — search_drug. Статус и даты регистрации "
        "в ГРЛС — check_drug_registration. Поля конкретной карточки ГРЛС — "
        "get_drug_card. Предельные цены производителей — get_zhnvlp_price. "
        "Письма Росздравнадзора по серии — check_recall. Текст инструкции "
        "не входит в загруженную выгрузку ГРЛС: get_instruction возвращает "
        "причину недоступности. Для размещённого API требуется MCP_PHARMA_API_KEY. "
        "Проверяйте ready, found и дату источника, если она указана. "
        "Сведения реестров справочные."
    ),
)

# A hosted lookup may consume the customer's request quota.
HOSTED_LOOKUP = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)

_client: PharmaClient | None = None
_client_lock = asyncio.Lock()
_settings = Settings.from_env()


async def _get_client() -> PharmaClient:
    global _client
    if _client is not None:
        return _client
    async with _client_lock:
        if _client is None:
            _client = PharmaClient(_settings)
            atexit.register(_close_client_atexit)
    assert _client is not None
    return _client


def _close_client_atexit() -> None:
    if _client is None:
        return
    try:
        asyncio.run(_client.aclose())
    except RuntimeError:
        pass


def _no_token_hint() -> dict[str, Any]:
    return {
        "error": "missing_token",
        "message_ru": (
            "Не задан MCP_PHARMA_API_KEY. Доступ к актуальным данным ГРЛС/ЖНВЛП "
            "— платный (тариф Pro). Ключ: https://atomno-mcp.ru/pricing#pharma-pro"
        ),
        "disclaimer": DISCLAIMER,
    }


def _invalid_input(hint: str) -> dict[str, Any]:
    return {
        "error": "invalid_input",
        "message": "Не заданы параметры поиска.",
        "hint": hint,
        "disclaimer": DISCLAIMER,
    }


async def _hosted_call(name: str, coro_factory) -> dict[str, Any]:
    if not _settings.has_token:
        return _no_token_hint()
    try:
        result = await coro_factory()
        result.setdefault("disclaimer", DISCLAIMER)
        return result
    except BackendError as exc:
        if exc.status_code == 401:
            return _no_token_hint()
        logger.warning("%s backend %s: %s", name, exc.status_code, exc.detail)
        return {"error": "backend_error", "status": exc.status_code, "message": exc.detail}
    except PharmaError as exc:
        logger.warning("%s failed: %s", name, exc)
        return {"error": "unavailable", "message": str(exc)}


async def _call(fn) -> dict[str, Any]:
    client = await _get_client()
    return await fn(client)


@mcp.tool(annotations=HOSTED_LOOKUP)
async def check_drug_registration(
    name: Annotated[str | None, Field(default=None, description="Торговое название для отбора записей ГРЛС.")] = None,
    mnn: Annotated[str | None, Field(default=None, description="Международное непатентованное наименование, например парацетамол.")] = None,
    ru_number: Annotated[str | None, Field(default=None, description="Номер регистрационного удостоверения для точной сверки.")] = None,
) -> dict[str, Any]:
    """Проверить статус регистрации препарата в ГРЛС по названию, МНН или номеру РУ.

    Укажите хотя бы один параметр. В matches возвращаются краткие реквизиты
    совпавших регистраций: номер РУ, держатель, статус и даты. Для сведений о
    форме выпуска и производителе конкретной записи используйте get_drug_card.
    ready=true, found=false означает отсутствие совпадений в загруженном срезе.
    """
    if not (name or mnn or ru_number):
        return _invalid_input("Укажите хотя бы одно: name, mnn или ru_number.")
    return await _hosted_call(
        "check_drug_registration",
        lambda: _call(lambda c: c.check_registration(name, mnn, ru_number)),
    )


@mcp.tool(annotations=HOSTED_LOOKUP)
async def get_drug_card(
    name: Annotated[str | None, Field(default=None, description="Известное торговое название, если номер РУ неизвестен.")] = None,
    ru_number: Annotated[str | None, Field(default=None, description="Номер РУ для выбора конкретной регистрации.")] = None,
) -> dict[str, Any]:
    """Получить подробную карточку ГРЛС по торговому названию или номеру РУ.

    Поле card содержит первую совпавшую запись, включая доступные сведения
    о формах выпуска, производителе и держателе. При нескольких совпадениях
    сверьте номер РУ в card и other_matches. При ready=true и found=false
    card равен null. Для сверки регистрационного статуса по МНН используйте
    check_drug_registration.
    """
    if not (name or ru_number):
        return _invalid_input("Укажите name или ru_number.")
    return await _hosted_call(
        "get_drug_card",
        lambda: _call(lambda c: c.get_card(name, ru_number)),
    )


@mcp.tool(annotations=HOSTED_LOOKUP)
async def search_drug(
    query: Annotated[str, Field(min_length=1, description="Торговое название или МНН для поиска совпадений в ГРЛС.")],
    limit: Annotated[int, Field(default=20, ge=1, le=100, description="Верхняя граница числа совпадений, по умолчанию 20.")] = 20,
) -> dict[str, Any]:
    """Найти варианты препарата в ГРЛС по торговому названию или МНН.

    Подходит, когда номер РУ ещё неизвестен. Ответ содержит matches и count,
    ограниченные limit. Используйте номер РУ подходящей записи для
    get_drug_card или check_drug_registration.
    """
    return await _hosted_call(
        "search_drug",
        lambda: _call(lambda c: c.search(query, limit)),
    )


@mcp.tool(annotations=HOSTED_LOOKUP)
async def get_zhnvlp_price(
    name: Annotated[str | None, Field(default=None, description="Торговое название для поиска в реестре цен ЖНВЛП.")] = None,
    mnn: Annotated[str | None, Field(default=None, description="МНН для отбора цен разных торговых наименований.")] = None,
) -> dict[str, Any]:
    """Найти зарегистрированные предельные отпускные цены производителей по названию или МНН.

    В items вернутся найденные записи ЖНВЛП с полем price_rub и доступными
    данными об упаковке, производителе и статусе. Для сравнения сверяйте именно
    упаковку и дату выгрузки. Сумма из реестра относится к предельной цене
    производителя.
    """
    if not (name or mnn):
        return _invalid_input("Укажите name или mnn.")
    return await _hosted_call(
        "get_zhnvlp_price",
        lambda: _call(lambda c: c.zhnvlp_price(name, mnn)),
    )


@mcp.tool(annotations=HOSTED_LOOKUP)
async def check_recall(
    name: Annotated[str | None, Field(default=None, description="Торговое название препарата для поиска писем.")] = None,
    series: Annotated[str | None, Field(default=None, description="Номер серии с упаковки или из документа, если известен.")] = None,
) -> dict[str, Any]:
    """Найти письма Росздравнадзора о контроле качества по названию лекарства или номеру серии.

    Для конкретной серии передайте её номер и известное торговое название.
    В items возвращаются письма с типом, номером, датой и серией. ready=true,
    found=false означает отсутствие совпавших писем в загруженной выгрузке.
    """
    if not (name or series):
        return _invalid_input("Укажите name или series.")
    return await _hosted_call(
        "check_recall",
        lambda: _call(lambda c: c.check_recall(name, series)),
    )


@mcp.tool(annotations=HOSTED_LOOKUP)
async def get_instruction(
    name: Annotated[str | None, Field(default=None, description="Торговое название для запроса инструкции, если номер РУ неизвестен.")] = None,
    ru_number: Annotated[str | None, Field(default=None, description="Номер РУ препарата, к которому относится запрос инструкции.")] = None,
) -> dict[str, Any]:
    """Узнать статус доступности текста инструкции по торговому названию или номеру РУ.

    Загруженная выгрузка ГРЛС содержит реквизиты регистрации, но не полный
    текст инструкции. При доступном размещённом API этот метод возвращает
    ready=false и причину в note или message_ru. Для форм выпуска и держателя
    используйте get_drug_card, для статуса и дат — check_drug_registration.
    """
    if not (name or ru_number):
        return _invalid_input("Укажите name или ru_number.")
    return await _hosted_call(
        "get_instruction",
        lambda: _call(lambda c: c.get_instruction(name, ru_number)),
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atomno-mcp-pharma",
        description=(
            "MCP server: Russian drug-reference client. Official GRLS, VEDL "
            "prices and Roszdravnadzor series letters. Instruction text is not "
            "in the GRLS dump."
        ),
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"atomno-mcp-pharma {__version__}",
        help="Show version and exit.",
    )
    parser.add_argument(
        "--transport",
        "-t",
        choices=_SUPPORTED_TRANSPORTS,
        default=_DEFAULT_TRANSPORT,
        help=f"MCP transport (default: {_DEFAULT_TRANSPORT}).",
    )
    parser.add_argument(
        "--host",
        default=_DEFAULT_HTTP_HOST,
        help=f"Host for http transports (default: {_DEFAULT_HTTP_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_DEFAULT_HTTP_PORT,
        help=f"Port for http transports (default: {_DEFAULT_HTTP_PORT}).",
    )
    parser.add_argument(
        "--log-level",
        "-l",
        choices=_VALID_LOG_LEVELS,
        default=None,
        help="Logging level; overrides MCP_PHARMA_LOG_LEVEL (default: INFO).",
    )
    return parser


def _resolve_log_level(cli_value: str | None) -> str:
    if cli_value is not None:
        return cli_value
    env_raw = os.environ.get("MCP_PHARMA_LOG_LEVEL")
    if env_raw is None:
        return "INFO"
    env_norm = env_raw.strip().upper()
    if env_norm in _VALID_LOG_LEVELS:
        return env_norm
    raise ValueError(
        f"MCP_PHARMA_LOG_LEVEL={env_raw!r} is invalid. "
        f"Allowed: {', '.join(_VALID_LOG_LEVELS)}."
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        log_level = _resolve_log_level(args.log_level)
    except ValueError as exc:
        parser.error(str(exc))
        return 2  # pragma: no cover

    logging.basicConfig(level=log_level)
    run_kwargs: dict[str, Any] = {"transport": args.transport}
    if args.transport in ("http", "sse", "streamable-http"):
        run_kwargs["host"] = args.host
        run_kwargs["port"] = args.port
    mcp.run(**run_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
