"""
Access moxfield and query decks for inclusion in the database.
"""

from typing import Optional
import requests
import cloudscraper

from threading import Lock
from time import sleep, monotonic
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import tqdm

from backend.utils import posix_time
from backend.decksource import _DeckSource


def _fmt(timestamp: float) -> str:
    """Format a POSIX timestamp as a readable UTC time."""
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime(
        '%Y-%m-%d %H:%M:%S UTC')


def _log(message: str) -> None:
    """Print a message with the local wall-clock time, without breaking
    any tqdm progress bar that is running."""
    tqdm.tqdm.write(f"{datetime.now().strftime('%H:%M:%S')} {message}")


def _log_page(index: int, paged_decks: list[dict]) -> None:
    """Report one page of search results."""
    if paged_decks:
        _log(f"[moxfield] Search page {index}: {len(paged_decks)} decks, "
             f"oldest listed "
             f"{_fmt(posix_time(paged_decks[-1]['lastUpdatedAtUtc']))}")
    else:
        _log(f"[moxfield] Search page {index}: empty")


class MoxfieldDeckSource(_DeckSource):
    def __init__(self) -> None:
        """
        Instantiates a moxfield deck source client.
        """
        super().__init__('moxfield')
        self.api_url = 'https://api.moxfield.com/v2/'
        # Use cloudscraper's own User-Agent for all requests so it matches
        # its TLS fingerprint.
        self.scraper = cloudscraper.create_scraper()

        # ----- Rate limiting -----

        # Minimum time between requests (seconds).
        # 0.5 = 2 requests/sec.
        self._min_interval = 1.0

        self._last_request = 0.0
        self._request_lock = Lock()

    def _throttle(self):
        """Ensure requests are not sent faster than the configured rate.
        Probably unnecessary but you never know with threads
        """
        with self._request_lock:
            elapsed = monotonic() - self._last_request

            if elapsed < self._min_interval:
                sleep(self._min_interval - elapsed)

            self._last_request = monotonic()

    def _get(self, url: str, **kwargs):
        """
        Perform a GET request with:
          - proactive throttling
          - automatic Retry-After handling
          - exponential backoff fallback
        """
        max_retries = 8
        short_url = url.replace(self.api_url, '')

        for attempt in range(max_retries):
            self._throttle()

            try:
                response = self.scraper.get(url, timeout=30, **kwargs)
            except requests.exceptions.RequestException as e:
                # Dropped connections / timeouts: back off like a 429
                wait = min(30 * 2 ** attempt, 600)
                _log(
                    f"[moxfield] Connection error ({e.__class__.__name__}) "
                    f"on {short_url}, attempt {attempt + 1}/{max_retries}. "
                    f"Retrying in {wait:.1f} seconds..."
                )
                sleep(wait)
                continue

            if response.status_code == requests.codes.ok:
                if attempt > 0:
                    _log(f"[moxfield] Recovered on {short_url} after "
                         f"{attempt} retr{'y' if attempt == 1 else 'ies'}")
                return response

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")

                if retry_after:
                    try:
                        # Retry-After specified as seconds
                        wait = float(retry_after)
                    except ValueError:
                        # Retry-After specified as an HTTP date
                        retry_time = parsedate_to_datetime(retry_after)

                        if retry_time.tzinfo is None:
                            retry_time = retry_time.replace(
                                tzinfo=timezone.utc
                            )

                        wait = (
                            retry_time -
                            datetime.now(timezone.utc)
                        ).total_seconds()

                    # Retry-After alone may not be enough; grow the wait
                    # on repeated 429s
                    wait = min(max(wait, 1) * (2 ** attempt), 600)
                else:
                    # Exponential backoff
                    wait = min(2 ** attempt, 60)

                _log(
                    f"[moxfield] Rate limited (429) on {short_url}, "
                    f"attempt {attempt + 1}/{max_retries}, "
                    f"Retry-After header: {retry_after!r}. "
                    f"Retrying in {wait:.1f} seconds..."
                )

                sleep(wait)
                continue

            _log(f"[moxfield] Unexpected status {response.status_code} "
                 f"on {short_url}")
            return response

        _log(f"[moxfield] Giving up on {short_url} after {max_retries} "
             f"attempts")
        raise RuntimeError(f"Exceeded maximum retries on {short_url}.")

    def get_deck(self, identifier) -> Optional[dict]:
        # Send a get request to the moxfield decks API.
        response = self._get(self.api_url + f'decks/all/{identifier}')
        # 404: deck deleted / made private -- safe to skip
        if response.status_code == requests.codes.not_found:
            _log(f"[moxfield] Deck {identifier} not found (404), skipping")
            return None
        # Any other failure must stop the run, so the deck is not skipped
        if response.status_code != requests.codes.ok:
            raise RuntimeError(
                f"Get deck from Moxfield with identifier {identifier} "
                f"failed with status code {response.status_code}")
        # Convert the deck data to our database format:
        deck_data = response.json()
        formatted_deck_data = MoxfieldDeckSource.to_standard_format(deck_data)
        # Return the deck data.
        return formatted_deck_data

    def get_new_decks(self, newest_deck_time: float = None):
        """
        Yield decks updated at or after newest_deck_time, oldest first.

        Decks are yielded one at a time so the caller can insert each as it
        arrives. Because they are oldest first and update_date is set to the
        search listing time, the newest update_date in the database never
        passes a deck that has not been inserted yet. Decks with a timestamp
        equal to the cutoff are re-fetched (inserts are upserts).
        """
        if newest_deck_time is None:
            # There is no limit to the search, not yet supported?
            # Use a fixed stop time instead:
            newest_deck_time = 1691118970
            _log("[moxfield] No Moxfield decks in database; using default "
                 "cutoff")
        _log(f"[moxfield] Cutoff: {_fmt(newest_deck_time)} "
             f"({newest_deck_time})")

        # (publicId, listing time) pairs, newest first
        collected = []

        index = 1
        paged_decks = self.get_new_decks_paginated(index)
        if paged_decks is None:
            raise ValueError(f"Moxfield search failed on page {index}")
        _log_page(index, paged_decks)

        while all((posix_time(deck['lastUpdatedAtUtc']) >= newest_deck_time)
                  for deck in paged_decks):
            # Search results are capped at 10,000 decks; pages past the cap
            # return an empty list, so stop instead of looping forever.
            if not paged_decks:
                _log(f"[moxfield] Search exhausted at page {index}; cutoff "
                     f"is older than the oldest reachable result. Decks "
                     f"between the cutoff and the oldest collected deck "
                     f"cannot be reached.")
                break
            for deck in paged_decks:
                collected.append((deck['publicId'],
                                  posix_time(deck['lastUpdatedAtUtc'])))

            index += 1
            paged_decks = self.get_new_decks_paginated(index)
            if paged_decks is None:
                raise ValueError(f"Moxfield search failed on page {index}")
            _log_page(index, paged_decks)

        for deck in paged_decks:
            if posix_time(deck['lastUpdatedAtUtc']) < newest_deck_time:
                break

            collected.append((deck['publicId'],
                              posix_time(deck['lastUpdatedAtUtc'])))

        total = len(collected)
        if collected:
            _log(f"[moxfield] Collected {total} deck ids from {index} "
                 f"page(s), listed {_fmt(collected[-1][1])} to "
                 f"{_fmt(collected[0][1])}; fetching oldest first "
                 f"(~{total * self._min_interval / 60:.0f} min minimum)")
        else:
            _log("[moxfield] No new decks to fetch")

        # Oldest first. get_deck raises on any failure except 404, so a
        # failure stops here before any newer deck is inserted.
        for number, (deck_id, listed_time) in enumerate(reversed(collected),
                                                        start=1):
            _log(f"[moxfield] [{number}/{total}] Fetching {deck_id} "
                 f"(listed {_fmt(listed_time)})")
            deck = self.get_deck(deck_id)
            if deck is None:  # 404: deck gone, nothing to insert
                continue
            # Use the search listing time, not the fetched time, so a deck
            # edited between search and fetch can't push the cutoff past
            # older decks that are not inserted yet.
            deck['update_date'] = listed_time
            yield deck

    def get_new_decks_paginated(
        self,
        page: int = 1
    ) -> Optional[list[dict]]:
        """
        Query the given page in the moxfield list of new decks (in reverse
        chronological order). If page not given, return the first page.

        :param page: Page of the list of new decks to return
        :return: metadata on most recent decks, as list of dictionaries
        """
        url = f"""{self.api_url}decks/search?pageNumber={page}&pageSize=64&sortType=updated&sortDirection=Descending&fmt=pauperEdh&board=mainboard"""
        response = self._get(url)
        if response.status_code != requests.codes.ok:
            print(f'Request failed: Get new decks: page {page}')
            print(f"status code: {response.status_code}")
            return None
        return response.json()['data']

    @staticmethod
    def to_standard_format(deck_data: dict) -> dict:
        """
        Convert the Moxfield deck dictionary format (eg from get_deck_data)
        to the format for database insertion

        :param deck_data: Moxfield deck data, as a dictionary
        :return: Dictionary with same information in database format
        """
        mainboard = []
        for card_name in deck_data['mainboard']:
            for _ in range(deck_data['mainboard'][card_name]['quantity']):
                mainboard.append(card_name)
        commanders = [commander_name for commander_name in
                      deck_data['commanders']]
        return {'_id': f"moxfield:{deck_data['publicId']}",
                'update_date': posix_time(deck_data['lastUpdatedAtUtc']),
                'commanders': commanders, 'cards': mainboard,
                'source': "moxfield"}


if __name__ == '__main__':
    expected = {
        '_id': 'moxfield:yH7w5QHvCEKJSjdnrzr1EQ', 'update_date': 1691549744.723,
        'commanders': [], 'cards': [], 'source': 'moxfield'}
    source = MoxfieldDeckSource()
    print(source.get_deck('yH7w5QHvCEKJSjdnrzr1EQ') == expected)
