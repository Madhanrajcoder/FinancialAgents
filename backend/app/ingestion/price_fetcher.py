import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from ..store import StoreError

logger = logging.getLogger(__name__)
PRICE_TABLE = "price_watchlist"
FETCH_TIMEOUT = 8
MAX_PAGE_BYTES = 4 * 1024 * 1024
AMAZON_INDIA_HOSTS = {"amazon.in", "www.amazon.in"}
AMAZON_SHARE_HOSTS = {"amzn.in", "www.amzn.in", "amzn.to"}


class ProductError(ValueError):
    pass


@dataclass(frozen=True)
class Product:
    marketplace: str
    key: str
    url: str


@dataclass(frozen=True)
class Observation:
    status: str
    price: Decimal | None = None
    title: str | None = None
    message: str | None = None


def secure_product_link(url):
    try:
        url = url.strip()
        link = urlsplit(url)
        if (link.scheme != "https" or link.username is not None or link.password is not None
                or link.port not in {None, 443} or "\\" in url or any(ord(char) <= 32 for char in url)):
            raise ValueError
        return link
    except ValueError:
        raise ProductError("Paste an HTTPS product link from Amazon India or Flipkart.") from None


def product_from_url(url):
    link = secure_product_link(url)
    if link.hostname in AMAZON_INDIA_HOSTS:
        match = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?:/|$)", link.path, re.I)
        if match:
            asin = match[1].upper()
            return Product("amazon", asin, f"https://www.amazon.in/dp/{asin}")
    if link.hostname in {"flipkart.com", "www.flipkart.com"}:
        match = re.fullmatch(r"/(?:[a-z0-9_-]+/)?p/(itm[a-z0-9]{8,30})/?", link.path, re.I)
        if match:
            listing = match[1].lower()
            values = parse_qs(link.query).get("pid", [])
            if values and (len(values) != 1 or not re.fullmatch(r"[A-Z0-9]{10,32}", values[0], re.I)):
                raise ProductError("The Flipkart product identifier is invalid.")
            pid = values[0].upper() if values else None
            query = "?" + urlencode({"pid": pid}) if pid else ""
            return Product("flipkart", pid or listing, f"https://www.flipkart.com{link.path.rstrip('/')}{query}")
    raise ProductError("Open the product page and copy its full Amazon India or Flipkart URL.")


def resolve_product_link(url, client=None):
    link = secure_product_link(url)
    if link.hostname not in AMAZON_SHARE_HOSTS:
        return product_from_url(link.geturl())
    if client is None:
        with httpx.Client(timeout=6) as client:
            return resolve_product_link(link.geturl(), client)

    allowed_hosts = AMAZON_SHARE_HOSTS | AMAZON_INDIA_HOSTS
    for _ in range(4):
        with_redirect = link._replace(fragment="")
        try:
            with client.stream("GET", with_redirect.geturl(), follow_redirects=False) as response:
                location = response.headers.get("Location") if response.is_redirect else None
        except httpx.RequestError:
            raise ProductError("The Amazon share link could not be opened. Try pasting the full product URL.") from None
        if not location:
            break
        link = secure_product_link(urljoin(with_redirect.geturl(), location))
        if link.hostname not in allowed_hosts:
            raise ProductError("The share link must open an Amazon India product page.")
        if link.hostname in AMAZON_INDIA_HOSTS:
            try:
                return product_from_url(link.geturl())
            except ProductError:
                continue
    raise ProductError("Open the Amazon share link in your browser and paste the full product URL.")


def inr_amount(value):
    try:
        amount = Decimal(str(value).strip().replace(",", ""))
        if amount.is_finite() and 0 < amount < Decimal("1e12") and amount == amount.quantize(Decimal("0.01")):
            return amount.quantize(Decimal("0.01"))
    except InvalidOperation:
        pass
    return None


def schema_nodes(value):
    nodes = value if isinstance(value, list) else [value]
    for node in nodes:
        if isinstance(node, dict):
            yield node
            if isinstance(node.get("@graph"), list):
                yield from (entry for entry in node["@graph"] if isinstance(entry, dict))


def schema_type(node, name):
    values = node.get("@type")
    return any(str(value).rsplit("/", 1)[-1] == name for value in (values if isinstance(values, list) else [values]))


def same_listing(product, url):
    try:
        other = product_from_url(urljoin(product.url, url))
    except ProductError:
        return False
    if product.marketplace != other.marketplace:
        return False
    if product.marketplace == "amazon":
        return product.key == other.key
    paths_match = urlsplit(product.url).path.rsplit("/", 1)[-1] == urlsplit(other.url).path.rsplit("/", 1)[-1]
    return paths_match and (product.key == other.key or product.key.startswith("itm") or other.key.startswith("itm"))


def structured_quote(page, product):
    matching = []
    for script in page.select('script[type="application/ld+json"]'):
        try:
            nodes = list(schema_nodes(json.loads(script.get_text())))
        except (ValueError, RecursionError):
            continue
        matching.extend(node for node in nodes if schema_type(node, "Product"))
    matching = [item for item in matching if not isinstance(item.get("url"), str) or same_listing(product, item["url"])]
    if product.marketplace == "flipkart" and not product.key.startswith("itm"):
        # A listing can include multiple variants. Match the SKU or a URL with the requested PID.
        matching = [
            item for item in matching
            if str(item.get("sku", "")).upper() == product.key
            or (not item.get("sku") and isinstance(item.get("url"), str)
                and parse_qs(urlsplit(item["url"]).query).get("pid", [""])[0].upper() == product.key)
        ]
    if len(matching) != 1:
        return None

    item, = matching
    offers = item.get("offers")
    offers = offers if isinstance(offers, list) else [offers]
    prices = set()
    unavailable = False
    for offer in offers:
        if not isinstance(offer, dict) or schema_type(offer, "AggregateOffer"):
            continue
        if isinstance(offer.get("url"), str) and not same_listing(product, offer["url"]):
            continue
        availability = str(offer.get("availability") or "").rsplit("/", 1)[-1].casefold()
        if availability in {"outofstock", "soldout", "discontinued", "preorder", "presale", "backorder", "instoreonly"}:
            unavailable = True
        elif offer.get("priceCurrency") == "INR" and (amount := inr_amount(offer.get("price"))) is not None:
            prices.add(amount)
    title = " ".join(item["name"].split())[:240] if isinstance(item.get("name"), str) else None
    if len(prices) == 1:
        return Observation("ok", prices.pop(), title)
    if not prices and unavailable:
        return Observation("out_of_stock", title=title, message="The store has no in-stock offer for this item.")
    return None


def amazon_quote(page, product):
    title = page.select_one("#productTitle")
    asin = page.select_one('input#ASIN')
    if not title or (asin and asin.get("value", "").upper() != product.key):
        return None
    name = " ".join(title.get_text(" ", strip=True).split())[:240]
    availability = page.select_one("#availability")
    if availability and re.search(r"unavailable|out of stock", availability.get_text(" ", strip=True), re.I):
        return Observation("out_of_stock", title=name, message="The store has no in-stock offer for this item.")
    selling_prices = page.select(
        "#corePrice_feature_div .a-price:not(.a-text-price) .a-offscreen, "
        "#corePriceDisplay_desktop_feature_div .a-price.priceToPay .a-offscreen, "
        "#price_inside_buybox, #priceblock_dealprice, #priceblock_ourprice"
    )
    prices = set()
    for tag in selling_prices:
        if match := re.fullmatch(r"(?:₹|INR)\s*([\d,.]+)", tag.get_text(strip=True), re.I):
            if (price := inr_amount(match[1])) is not None:
                prices.add(price)
    return Observation("ok", prices.pop(), name) if len(prices) == 1 else None


def fetch_product_price(client, url):
    try:
        product = product_from_url(url)
    except ProductError as error:
        return Observation("error", message=str(error))

    blocked = Observation("blocked", message="The store blocked the automatic check. You can enter the price manually.")
    try:
        deadline = monotonic() + FETCH_TIMEOUT
        with client.stream("GET", product.url, follow_redirects=False, headers={"Accept": "text/html"}) as response:
            if response.status_code in {401, 403, 429}:
                return blocked
            if not response.is_success:
                return Observation("error", message="The store did not return the product page. You can enter the price manually.")
            content = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                content.extend(chunk)
                if len(content) > MAX_PAGE_BYTES or monotonic() > deadline:
                    return Observation("error", message="The product page took too long or was too large to read.")
            encoding = response.charset_encoding or "utf-8"
        page = BeautifulSoup(content.decode(encoding, errors="replace"), "html.parser")
        if page.select_one('form[action*="validateCaptcha"], #captchacharacters, #px-captcha'):
            return blocked
        canonical = page.select_one('link[rel="canonical"][href]')
        if canonical is None or same_listing(product, canonical["href"]):
            quote = structured_quote(page, product)
            if quote is None and product.marketplace == "amazon":
                quote = amazon_quote(page, product)
            if quote is not None:
                return quote
    except (httpx.HTTPError, LookupError, RecursionError, ValueError):
        pass
    return Observation("error", message="An INR price could not be read. You can enter the price manually.")


def fetch_watchlist_prices(client, watches):
    quotes = {}
    for watch in watches:
        url = watch["product_url"]
        if url not in quotes:
            started = datetime.now(timezone.utc)
            quotes[url] = (fetch_product_price(client, url), started)
        quote, started = quotes[url]
        yield watch, quote, started


def record_check(store, watch, quote, checked_at):
    rows = store.request("POST", "rest/v1/rpc/record_price_check", data={
        "p_watch_id": str(watch["id"]), "p_user_id": str(watch["user_id"]), "p_checked_at": checked_at.isoformat(),
        "p_price": str(quote.price) if quote.price is not None else None, "p_title": quote.title,
        "p_status": quote.status, "p_message": quote.message,
    })
    return rows[0] if rows else None


def evaluate_watchlist(store, client, watches):
    deals, failures = [], 0
    for watch, quote, started in fetch_watchlist_prices(client, watches):
        try:
            saved = record_check(store, watch, quote, started)
        except StoreError as error:
            logger.warning("Price check could not be saved (%s).", error.status)
            failures += 1
            continue
        failed = quote.status in {"blocked", "error"}
        failures += failed
        if not saved or saved["last_price"] is None or saved["target_price"] is None:
            continue
        manual = saved["last_price_source"] == "manual"
        if quote.status != "ok" and not (failed and manual):
            continue
        price, target = Decimal(str(saved["last_price"])), Decimal(str(saved["target_price"]))
        if price <= target:
            deals.append({
                "title": saved["title"] or ("Amazon India product" if watch["marketplace"] == "amazon" else "Flipkart product"),
                "product_url": watch["product_url"], "current_price": str(price), "target_price": str(target),
                "price_source": saved["last_price_source"],
            })
    return deals, failures


