"""
Periodically update the deck data.
"""
from typing import Optional
import json
import os
import time
import requests
from pathlib import Path
import re
from backend.database import MongoDatabase
from backend.decksource import _DeckSource
from backend.moxfield import MoxfieldDeckSource
from backend.archidekt import ArchidektDeckSource
from backend.scryfall import get_card_from_scryfall, build_scryfall_index, \
    normalize_name
from backend.legality import is_legal
import tqdm


def get_latest_bulk_file(directory: str = '../scryfall_data',
                         delete_older: bool = True) -> str:
    """
    Download the latest "oracle-data" cards and then saves them to a file labeled
    "oracle-data-X.json".

    :param directory: Directory to save the oracle data
    :param delete_older: if True, delete older oracle-data files. Default True
    :return: the filepath of the newly downloaded oracle data
    """
    bulk_data_requests = requests.get('https://api.scryfall.com/bulk-data', headers={
        "User-Agent": "PDHREC/1.0",
        "Accept": "*/*"
    }
    )

    BASE_DIR = Path(__file__).resolve().parent
    directory = os.path.join(BASE_DIR, directory)

    if bulk_data_requests.status_code != requests.codes.ok:
        print('Request failed: Querying bulk data')
        return None
    bulk_data_json = bulk_data_requests.json()
    newest_version = [card_data for card_data in bulk_data_json['data']
                      if card_data['type'] == 'oracle_cards'][0]
    newest_filename = newest_version['jsonl_download_uri'].split('/')[-1]
    newest_filepath = f'{directory}/{newest_filename}'
    print('Checking bulk file version')
    # If the latest data is not downloaded, save it
    if not os.path.isfile(newest_filepath):
        print('New bulk file found')
        newest_data_requests = requests.get(newest_version['jsonl_download_uri'], headers={
            "User-Agent": "PDHREC/1.0",
            "Accept": "*/*"
        })
        if newest_data_requests.status_code != requests.codes.ok:
            print('Request failed: Downloading bulk data')
            raise ValueError('Request failed: Downloading bulk data')
        with open(newest_filepath, 'wb') as newest_file:
            newest_file.write(newest_data_requests.content)
        if delete_older:  # Delete older data files
            data_files = os.listdir(f'{directory}')
            for file in data_files:
                if file.startswith('oracle-cards') and file != newest_filename:
                    print(f'Deleting {file}')
                    os.remove(os.path.join(directory, file))
        return newest_filepath

    # If file is already downloaded, no update needed
    return newest_filepath


def get_latest_full_bulk_file(directory: str = '../scryfall_data',
                              delete_older: bool = True) -> str:
    """
    Download the latest "full" (default_cards) bulk data and save it to a
    file labeled "default-cards-X.json".

    default_cards contains every printing of every card (one language per
    card), unlike oracle_cards which collapses each card down to a single
    printing. This is the file backend.scryfall.build_scryfall_index expects,
    since choose_image needs multiple printings per card to pick the best
    image from.

    This function is independent of get_latest_bulk_file (oracle_cards) --
    it downloads to the same directory but tracks its own "default-cards"
    filename prefix for version checking / cleanup, so it does not interact
    with or affect the oracle data file in any way.

    :param directory: Directory to save the full bulk data
    :param delete_older: if True, delete older default-cards files. Default True
    :return: the filepath of the newly downloaded full bulk data
    """
    bulk_data_requests = requests.get('https://api.scryfall.com/bulk-data', headers={
        "User-Agent": "PDHREC/1.0",
        "Accept": "*/*"
    }
    )
    BASE_DIR = Path(__file__).resolve().parent
    directory = os.path.join(BASE_DIR, directory)

    if bulk_data_requests.status_code != requests.codes.ok:
        print('Request failed: Querying bulk data')
        return None
    bulk_data_json = bulk_data_requests.json()
    newest_version = [card_data for card_data in bulk_data_json['data']
                      if card_data['type'] == 'default_cards'][0]
    newest_filename = newest_version['jsonl_download_uri'].split('/')[-1]
    newest_filepath = f'{directory}/{newest_filename}'
    print('Checking full bulk file version')
    # If the latest data is not downloaded, save it
    if not os.path.isfile(newest_filepath):
        print('New full bulk file found')
        newest_data_requests = requests.get(newest_version['jsonl_download_uri'], headers={
            "User-Agent": "PDHREC/1.0",
            "Accept": "*/*"
        })
        if newest_data_requests.status_code != requests.codes.ok:
            print('Request failed: Downloading full bulk data')
            raise ValueError('Request failed: Downloading full bulk data')
        with open(newest_filepath, 'wb') as newest_file:
            newest_file.write(newest_data_requests.content)
        if delete_older:  # Delete older data files
            data_files = os.listdir(f'{directory}')
            for file in data_files:
                if file.startswith('default-cards') and file != newest_filename:
                    print(f'Deleting {file}')
                    os.remove(os.path.join(directory, file))
        return newest_filepath

    # If file is already downloaded, no update needed
    return newest_filepath


def perform_update(database: MongoDatabase, deck_sources: list[_DeckSource]) -> \
        None:
    """
    Insert new decks from the deck sources, bring every card in the database
    up to date with the latest Scryfall bulk data, then check the legality of
    decks that are new or contain a card whose legality changed.

    :param deck_sources: A list of DeckSources to load decks from.
    :param database: A Database object containing all card information
    """
    # Step 1: Add new decks from all sources to the database
    for source in deck_sources:
        if not add_source_to_database(source, database):
            print(f"Error adding decks from {source.__class__.__name__}")

    # Download bulk data. The oracle_cards file is downloaded here to
    # preserve existing behavior for anything else in the codebase that
    # depends on get_latest_bulk_file; its return value is otherwise unused
    # in this function. The default_cards ("full") file is used to build
    # the card_index used for card lookups below.
    oracle_bulk_filepath = get_latest_bulk_file()
    full_bulk_filepath = get_latest_full_bulk_file()
    if not full_bulk_filepath:
        # Without bulk data every card would look missing; don't touch them
        raise RuntimeError('Could not get Scryfall bulk data')
    card_index = build_scryfall_index(full_bulk_filepath)

    # Steps 2-3: Bring every card up to date with the bulk data, and mark
    # decks containing cards whose legality changed for a re-check
    reconcile_cards(database, card_index)

    # Decks being re-checked can contain cards that were never added to the
    # database (e.g. old decks re-checked because one of their cards became
    # legal). Add and fill in those cards now, so step 4 can check them and
    # no card is left without data. Filling them in can mark more decks for
    # a re-check, so repeat until nothing is missing.
    while True:
        query = {'needsLegalityCheck': True}
        names = set(database.decks.distinct('cards', query)) | \
            set(database.decks.distinct('commanders', query))
        known = {card['name'] for card in database.cards.find(
            {'name': {'$in': list(names)}}, {'name': 1})}
        missing = names - known
        if not missing:
            break
        tqdm.tqdm.write(f'Adding {len(missing)} cards from decks being '
                        f're-checked')
        for name in missing:
            database.insert_card({'name': name, 'needsUpdate': True})
        reconcile_cards(database, card_index,
                        card_filter={'name': {'$in': list(missing)}})

    # Step 4: Check each deck for illegal cards
    cards_cache = {}
    # Save all decks to close cursor
    decks_needing_check = []
    for deck in database.decks.find({'needsLegalityCheck': True}):
        decks_needing_check.append(deck)

    all_card_names = set()
    for deck in database.decks.find({'needsLegalityCheck': True}):
        all_card_names.update(deck['commanders'])
        all_card_names.update(deck['cards'])

    for card_doc in database.cards.find({'name': {'$in': list(all_card_names)}}):
        cards_cache[card_doc['name']] = card_doc

    for deck in tqdm.tqdm(decks_needing_check):
        # print(deck)
        legal = is_legal(deck, cards_cache, database)
        deck['needsLegalityCheck'] = False
        deck['isLegal'] = legal
        # Always insert so future checks can see if future downshifts make legal
        database.insert_deck(deck, cards_cache)
        if not legal:
            if deck['source'] == "moxfield":
                tqdm.tqdm.write(
                    f"Illegal deck: https://moxfield.com/decks/{deck['_id'][9:]}")
            elif deck['source'] == 'archidekt':
                tqdm.tqdm.write(
                    f"Illegal deck: https://archidekt.com/decks/{deck['_id'][10:]}")
            else:
                tqdm.tqdm.write(f"Illegal deck from unknown source. ID ="
                                f" {deck['_id']}")


# Card fields computed by get_card_from_scryfall that are compared and stored
CARD_FIELDS = ('image_urls', 'released', 'color_identities',
               'legal_in_mainboard', 'legal_as_commander', 'type_line',
               'mana_value', 'error')
# Fields that affect whether a deck is legal
LEGALITY_FIELDS = ('legal_in_mainboard', 'legal_as_commander',
                   'color_identities')
# Refuse to write if more cards than this would go from legal to illegal in
# one run. Real bans are a handful of cards; a mass change most likely means
# bad Scryfall data (e.g. a truncated bulk file or commander list).
MAX_NEWLY_ILLEGAL = 100


def reconcile_cards(database: MongoDatabase, card_index: dict,
                    dry_run: bool = False,
                    max_newly_illegal: int = MAX_NEWLY_ILLEGAL,
                    card_filter: Optional[dict] = None) -> dict:
    """
    Recompute every card in the database from the Scryfall bulk data and
    write the cards that changed. Decks containing a card whose legality or
    color identity changed are marked needsLegalityCheck.

    This replaces updating only the cards in recently released sets, which
    missed legality changes made after a set's release (Scryfall updates
    pauper commander legality about a week after release), bans and
    downshifts.

    Cards already in the database that aren't in the bulk data are left as
    they are (no live Scryfall request). Cards marked needsUpdate are looked
    up live if they aren't in the bulk data, as before.

    :param database: database whose cards to update
    :param card_index: bulk data index from build_scryfall_index
    :param dry_run: if True, report what would change without writing
    :param max_newly_illegal: raise RuntimeError instead of writing if more
        cards than this would go from legal to illegal
    :param card_filter: optional MongoDB filter to check only some cards
    :return: a report dict: 'updates' (list of (name, {field: (old, new)})),
        'legality_changed' (names), 'newly_illegal' (names), 'kept_existing'
        (names whose lookup failed so the stored data was kept),
        'not_in_bulk' (count of skipped cards), 'decks_to_recheck' (count)
    """
    scryfall_cache = {}
    stored_cards = list(database.cards.find(card_filter or {}, {'_id': 0}))

    updates = []            # (card_data, fields_to_remove) for the database
    changes = []            # (name, {field: (old, new)}) for reporting
    legality_changed = []
    newly_illegal = []
    kept_existing = []
    not_in_bulk = 0

    for stored in tqdm.tqdm(stored_cards, desc='Checking cards'):
        name = stored['name']
        needs_update = stored.get('needsUpdate', False)

        if normalize_name(name) not in card_index and not needs_update:
            not_in_bulk += 1
            continue

        card_data = get_card_from_scryfall(name, card_index, scryfall_cache)

        # Don't replace good stored data with an error placeholder
        if card_data.get('error') and not needs_update \
                and not stored.get('error'):
            kept_existing.append(name)
            continue

        changed = {field: (stored.get(field), card_data.get(field))
                   for field in CARD_FIELDS
                   if stored.get(field) != card_data.get(field)}
        if not changed and not needs_update:
            continue

        fields_to_remove = [field for field in CARD_FIELDS
                            if field in stored and field not in card_data]
        card_data['updated'] = time.time()
        updates.append((card_data, fields_to_remove))
        changes.append((name, changed))

        if any(field in changed for field in LEGALITY_FIELDS):
            legality_changed.append(name)
        if (stored.get('legal_in_mainboard') and
                not card_data.get('legal_in_mainboard')) or \
                (stored.get('legal_as_commander') and
                 not card_data.get('legal_as_commander')):
            newly_illegal.append(name)

    deck_query = {'$or': [{'cards': {'$in': legality_changed}},
                          {'commanders': {'$in': legality_changed}}]}
    decks_to_recheck = (database.decks.count_documents(deck_query)
                        if legality_changed else 0)

    report = {'updates': changes, 'legality_changed': legality_changed,
              'newly_illegal': newly_illegal, 'kept_existing': kept_existing,
              'not_in_bulk': not_in_bulk,
              'decks_to_recheck': decks_to_recheck}

    tqdm.tqdm.write(
        f'Cards: {len(stored_cards)} checked, {len(updates)} to update, '
        f'{len(legality_changed)} with legality changes '
        f'({len(newly_illegal)} newly illegal), {not_in_bulk} not in bulk '
        f'data (left as is), {len(kept_existing)} lookups failed (kept '
        f'stored data). Decks to re-check: {decks_to_recheck}')

    if len(newly_illegal) > max_newly_illegal:
        raise RuntimeError(
            f'{len(newly_illegal)} cards would become illegal (limit '
            f'{max_newly_illegal}), e.g. {newly_illegal[:10]}. Not writing; '
            f'check the Scryfall data.')

    if dry_run:
        return report

    database.update_cards(updates)
    if legality_changed:
        database.decks.update_many(deck_query,
                                   {'$set': {'needsLegalityCheck': True}})
    return report


def add_source_to_database(source: _DeckSource, database) -> bool:
    """
    Gets new decks from the source and inserts them into the database,
    only newer decks than the most recently updated database deck.

    :param source: A _DeckSource object to collect decks from.
    :param database: A Database object to insert decks into.
    :return: True if all decks updated, False if an error occurred.
    """
    tqdm.tqdm.write(f"Inserting decks from {source.__class__.__name__} into"
                    f" {database.__class__.__name__}")
    latest_updated_deck = database.decks.find_one(
        {'source': source.name}, sort=[('update_date', -1)]
    )
    # If the database starts empty, we pick an arbitrary amount of time.
    if latest_updated_deck is None:
        latest_updated_time = None
    else:
        latest_updated_time = latest_updated_deck['update_date']

    try:
        decks_to_update = source.get_new_decks(latest_updated_time)

        for deck in tqdm.tqdm(decks_to_update):
            tqdm.tqdm.write(f"Inserting {deck['_id']}")
            deck['needsLegalityCheck'] = True
            database.insert_deck(deck)
        return True
    except (ValueError, RuntimeError) as e:
        # Decks inserted before the failure are kept; the next run resumes
        # from the newest one.
        tqdm.tqdm.write(f"{source.__class__.__name__} stopped: {e}")
        resume_deck = database.decks.find_one(
            {'source': source.name}, sort=[('update_date', -1)]
        )
        if resume_deck is not None:
            tqdm.tqdm.write(
                f"Decks inserted before the failure were kept. Next run "
                f"resumes from update_date {resume_deck['update_date']} "
                f"(deck {resume_deck['_id']})")
        return False


if __name__ == '__main__':
    with open('../server-token.json') as server_token_file:
        connection_string = json.load(server_token_file)['connection']
    test_database = MongoDatabase(connection_string)
    test_source = ArchidektDeckSource()
    perform_update(test_database, [test_source])
