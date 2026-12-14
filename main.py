
import requests
import os
import json
import re
import logging
from bs4 import BeautifulSoup
from typing import List
from zipcodes import get_neighborhoods_for_zipcode

TEST_MODE = False
LOG_LEVEL = logging.INFO

LOG_FORMAT = '[%(levelname)s] %(asctime)s %(message)s'

HTTP_HDRS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Firefox/106.0',
    'Accept': 'text/html,application/xhtml+xml',
    'Accept-Language': 'en-US,en;q=0.5'
}


def get_value_from_config(path):
    with open("config.json") as file:
        data = json.load(file)
    for prop in path:
        data = data[prop]
    return data


def get_links_to_offers() -> dict:
    html = get_html_from_saga()
    if not html:
        return {}

    soup = BeautifulSoup(html, "html.parser")
    all_links = []

    for link in soup.find_all('a'):
        href = link.get("href", "")
        if "/immobiliensuche/immo-detail/" in href:
            all_links.append("https://www.saga.hamburg" + href)

    all_links = list(set(all_links))

    return {
        "apartments": [
            link for link in all_links
            if any(x in link.lower() for x in ["wohnung", "apartment", "zimmer"])
        ],
        "offices": [
            link for link in all_links
            if any(x in link.lower() for x in ["buro", "büro", "gewerbe"])
        ],
        "parking": [
            link for link in all_links
            if any(x in link.lower() for x in ["stellplatz"])
        ]
    }


def get_html_from_saga():
    url = "https://www.saga.hamburg/immobiliensuche?Kategorie=APARTMENT"
    try:
        resp = requests.get(url, headers=HTTP_HDRS, timeout=30)
        resp.raise_for_status()
        return resp.text
    except requests.exceptions.RequestException as e:
        logging.error("SAGA request failed: %s", e)
        return None


def send_msg_to_telegram(msg, chat_id):
    if TEST_MODE:
        return

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        logging.error("TELEGRAM_BOT_TOKEN is missing")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    try:
        resp = requests.post(
            url,
            data={
                "chat_id": chat_id,
                "text": msg,
                "parse_mode": "Markdown"
            },
            timeout=30
        )
        if resp.status_code != 200:
            logging.error("Telegram error: %s", resp.text)
    except requests.exceptions.RequestException as e:
        logging.error("Telegram request failed: %s", e)


def post_offer_to_telegram(offer_details, chat_id):
    zipcode = offer_details.get("zipcode")

    if zipcode:
        neighborhoods = get_neighborhoods_for_zipcode(zipcode)
        details = "Rent: {}€, Rooms: {}, Location: {} {}".format(
            offer_details.get("rent"),
            offer_details.get("rooms", "?"),
            zipcode,
            "/".join(neighborhoods)
        )
    else:
        details = "Rent: {}€, Rooms: {}".format(
            offer_details.get("rent"),
            offer_details.get("rooms", "?")
        )

    send_msg_to_telegram(details, chat_id)
    send_msg_to_telegram(offer_details.get("link", ""), chat_id)


def is_offer_known(offer: str):
    if not os.path.exists("known_offers.txt"):
        return False

    with open("known_offers.txt") as file:
        return offer in file.read().splitlines()


def add_offers_to_known_offers(offers: dict):
    known = set()

    if os.path.exists("known_offers.txt"):
        with open("known_offers.txt") as file:
            known = set(file.read().splitlines())

    with open("known_offers.txt", "a") as file:
        for offer_list in offers.values():
            for link in offer_list:
                if link not in known:
                    file.write(link + "\n")
                    known.add(link)


def get_zipcode(offer_soup) -> int | None:
    for div in offer_soup.find_all('div', class_='text-xl'):
        res = re.findall(r'\d{5}', str(div.string))
        if res:
            return int(res[0])
    return None


def get_rent(offer_soup) -> float:
    row = offer_soup.find("td", string="Gesamtmiete")
    if not row:
        raise ValueError("Gesamtmiete not found")

    value = row.find_next("td").get_text(strip=True)
    value = value.replace("€", "").replace(" ", "")
    value = value.replace(".", "").replace(",", ".")
    return float(value)


def get_rooms(offer_soup) -> int | None:
    row = offer_soup.find("td", string="Zimmer")
    if not row:
        return None

    rooms_string = row.find_next("td").get_text(strip=True)

    try:
        return int(rooms_string)
    except ValueError:
        if ',' in rooms_string:
            return int(rooms_string.split(',')[0])
        if '1/2' in rooms_string:
            return int(rooms_string.split(' ')[0])
        return None


def get_offer_details(url: str) -> dict:
    try:
        resp = requests.get(url, headers=HTTP_HDRS, timeout=30)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        return {
            "rent": get_rent(soup),
            "rooms": get_rooms(soup),
            "zipcode": get_zipcode(soup),
            "link": url
        }
    except Exception as e:
        logging.warning("Could not read offer %s: %s", url, e)
        return {}


def offers_that_match_criteria(links_to_all_offers, chat_id) -> List[dict]:
    matching_offers = []
    criteria = get_value_from_config(["chats", chat_id, "criteria"])

    offers = links_to_all_offers.get(
        criteria.get("category", "apartments"), []
    )

    for link in offers:
        if is_offer_known(link):
            continue

        details = get_offer_details(link)
        if not details:
            continue

        rent = details.get("rent")
        rooms = details.get("rooms")

        if rent is None or rent > criteria.get("rent_until", float("inf")):
            continue

        if rent < criteria.get("rent_from", 0):
            continue

        min_rooms = criteria.get("min_rooms", 0)
        if min_rooms and (rooms is None or rooms < min_rooms):
            continue

        whitelist = criteria.get("zipcode_whitelist", False)
        if whitelist:
            zipcode = details.get("zipcode")
            if not zipcode or zipcode not in whitelist:
                continue

        matching_offers.append(details)

    return matching_offers


if __name__ == "__main__":
    logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)

    chat_ids = get_value_from_config(["chats"]).keys()
    current_offers = get_links_to_offers()

    if not current_offers:
        logging.warning("No offers retrieved from SAGA.")
    else:
        for chat_id in chat_ids:
            logging.info("Checking offers for chat %s", chat_id)

            matching_offers = offers_that_match_criteria(
                current_offers, chat_id
            )

            for offer in matching_offers:
                post_offer_to_telegram(offer, chat_id)
                logging.info("Sent offer: %s", offer["link"])

        add_offers_to_known_offers(current_offers)

    logging.info("Run completed.")
