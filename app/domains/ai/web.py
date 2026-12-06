"""Bounded public-web tools for the administrator AI agent."""

import asyncio
import ipaddress
import json
import socket
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
import httpx

from app.config import Settings
from app.domains.assistant.providers import BLOCKED_HOST_SUFFIXES, is_public_address


class WebToolInputError(Exception):
    pass


SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Search the public internet for up-to-date information. Returns source URLs and snippets.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 500}},
            "required": ["query"],
        },
    },
}

READ_URL_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_url",
        "description": "Open and read a public HTTP/HTTPS webpage. Returns the final URL and page text.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string", "maxLength": 2048}},
            "required": ["url"],
        },
    },
}


def _validate_public_url(raw: str) -> str:
    if not raw or len(raw) > 2048:
        raise WebToolInputError("url must be non-empty and at most 2048 characters")
    try:
        parts = urlsplit(raw.strip())
    except ValueError:
        raise WebToolInputError("Invalid URL") from None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise WebToolInputError("Only absolute http:// and https:// URLs are allowed")
    if parts.username or parts.password or parts.fragment:
        raise WebToolInputError("URL credentials and fragments are not allowed")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise WebToolInputError("Invalid URL port") from None
    if port not in {80, 443}:
        raise WebToolInputError("Only standard HTTP/HTTPS ports are allowed")

    host = parts.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(BLOCKED_HOST_SUFFIXES) or ("." not in host and ":" not in host):
        raise WebToolInputError("URL host is not publicly reachable")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_address(str(address)):
            raise WebToolInputError("URL host is not publicly reachable")
    return parts.geturl()


class PublicResolver(aiohttp.abc.AbstractResolver):
    """Resolve only globally routable addresses; aiohttp connects to these exact results."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
            resolved = {(info[0], info[4][0]) for info in infos}
        else:
            resolved = {(socket.AF_INET6 if address.version == 6 else socket.AF_INET, str(address))}
        if not resolved or not all(is_public_address(address) for _, address in resolved):
            raise WebToolInputError("URL host resolves to a non-public address")
        if family != socket.AF_UNSPEC:
            resolved = {
                (resolved_family, address)
                for resolved_family, address in resolved
                if resolved_family == family
            }
        if not resolved:
            raise OSError("No address for requested IP family")
        return [
            {
                "hostname": host,
                "host": address,
                "port": port,
                "family": resolved_family,
                "proto": socket.IPPROTO_TCP,
                "flags": 0,
            }
            for resolved_family, address in resolved
        ]

    async def close(self) -> None:
        return None


async def _search(query: str, settings: Settings) -> dict[str, Any]:
    query = query.strip()
    if not 2 <= len(query) <= 500:
        raise WebToolInputError("query must be between 2 and 500 characters")
    search_url = settings.ai_web_search_url.strip()
    if not search_url:
        return {"error": "Web search is not configured; set AI_WEB_SEARCH_URL."}
    max_results = max(1, min(20, settings.ai_web_max_results))
    try:
        async with (
            httpx.AsyncClient(timeout=settings.ai_web_timeout_seconds, follow_redirects=False) as client,
            client.stream(
                "GET",
                search_url,
                params={"q": query, "format": "json", "categories": "general"},
            ) as response,
        ):
            if response.status_code == 403:
                return {
                    "error": "SearXNG denied JSON search. Enable search.formats: [html, json] in settings.yml."
                }
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > settings.ai_web_max_response_bytes:
                    return {"error": "Search provider response exceeds the maximum size."}
            data = json.loads(body)
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        return {"error": f"Search provider request failed: {type(exc).__name__}"}
    if not isinstance(data, dict):
        return {"error": "Search provider returned an invalid response."}
    search_results = data.get("results")
    if not isinstance(search_results, list):
        return {"error": "Search provider returned an invalid results list."}
    results = []
    for item in search_results[:max_results]:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "title": str(item.get("title", ""))[:500],
                "url": str(item.get("url", ""))[:2048],
                "content": str(item.get("content", ""))[:2000],
                "score": item.get("score"),
            }
        )
    return {"query": query, "results": results, "unresponsive_engines": data.get("unresponsive_engines", [])}


async def _read_url(raw_url: str, settings: Settings) -> dict[str, Any]:
    url = _validate_public_url(raw_url)
    headers = {
        "User-Agent": "B2B-EdTech-AI-Agent/1.0",
        "Accept": "text/html,text/plain,application/xhtml+xml",
    }
    timeout = aiohttp.ClientTimeout(total=settings.ai_web_timeout_seconds)
    connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector, auto_decompress=True) as client:
        for _ in range(4):
            try:
                async with client.get(url, headers=headers, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise WebToolInputError("Page redirected without a Location header")
                        url = _validate_public_url(urljoin(url, location))
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").lower()
                    if not (
                        content_type.startswith("text/") or "html" in content_type or "xml" in content_type
                    ):
                        raise WebToolInputError("URL does not return a readable text or HTML page")
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        body.extend(chunk)
                        if len(body) > settings.ai_web_max_response_bytes:
                            raise WebToolInputError("Page exceeds the maximum download size")
                    try:
                        text = bytes(body).decode(response.charset or "utf-8", errors="replace")
                    except LookupError:
                        text = bytes(body).decode("utf-8", errors="replace")
                    page_text, links = _html_to_text(text, content_type)
                    return {
                        "url": str(response.url),
                        "content_type": content_type,
                        "text": page_text[: settings.ai_web_page_chars],
                        "links": [
                            {"url": urljoin(str(response.url), link["url"]), "text": link["text"]}
                            for link in links[:100]
                        ],
                    }
            except aiohttp.ClientResponseError as exc:
                return {"error": f"Page returned HTTP {exc.status}"}
        raise WebToolInputError("Too many redirects")


def _html_to_text(content: str, content_type: str) -> tuple[str, list[dict[str, str]]]:
    if "html" not in content_type and "xml" not in content_type:
        return content, []
    try:
        from html.parser import HTMLParser

        class TextExtractor(HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []
                self.hidden_depth = 0
                self.links: list[dict[str, str]] = []
                self.active_link: dict[str, str] | None = None

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag in {"script", "style", "noscript", "svg"}:
                    self.hidden_depth += 1
                elif tag == "a" and not self.hidden_depth:
                    href = dict(attrs).get("href")
                    if href:
                        self.active_link = {"url": href, "text": ""}
                elif tag in {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr"}:
                    self.parts.append("\n")

            def handle_endtag(self, tag: str) -> None:
                if tag in {"script", "style", "noscript", "svg"} and self.hidden_depth:
                    self.hidden_depth -= 1
                elif tag in {"p", "div", "li", "h1", "h2", "h3", "h4", "tr"}:
                    self.parts.append("\n")
                elif tag == "a" and self.active_link is not None:
                    href = self.active_link["url"]
                    if urlsplit(href).scheme in {"", "http", "https"}:
                        self.links.append(self.active_link)
                    self.active_link = None

            def handle_data(self, data: str) -> None:
                if not self.hidden_depth:
                    self.parts.append(data)
                    if self.active_link is not None:
                        self.active_link["text"] += data

        parser = TextExtractor()
        parser.feed(content)
        lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
        clean_links = [
            {"url": link["url"], "text": " ".join(link["text"].split())[:300]} for link in parser.links
        ]
        return "\n".join(line for line in lines if line), clean_links
    except ValueError, AssertionError:
        return content, []


async def execute_web_tool(name: str, args: dict[str, Any], settings: Settings) -> str:
    try:
        if name == "web_search":
            result = await _search(str(args.get("query", "")), settings)
        elif name == "read_url":
            result = await _read_url(str(args.get("url", "")), settings)
        else:
            raise WebToolInputError(f"Unknown web tool: {name}")
    except (TimeoutError, aiohttp.ClientError) as exc:
        result = {"error": f"Web request failed: {type(exc).__name__}"}
    return json.dumps(result, ensure_ascii=False)
