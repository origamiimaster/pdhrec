"""
Generates files to build the frontend.
"""
import gzip
import json
from backend.aggregator import get_all_scores, get_card_color_identities
from backend.database import MongoDatabase
from backend.moxfield import MoxfieldDeckSource
from backend.archidekt import ArchidektDeckSource
from backend.prices import save_price_dictionary
from backend.utils import normalize_cardnames
from backend.update import perform_update, get_latest_bulk_file
from backend.scryfall import normalize_name
import tqdm


def main():
    # Create a connection to the database
    with open('server-token.json') as server_token_file:
        connection_string = json.load(server_token_file)['connection']
    database = MongoDatabase(connection_string)
    sources = [
        ArchidektDeckSource(),
        MoxfieldDeckSource()
    ]

    # Commit updates to the database
    print('Updating database')
    perform_update(database, sources)

    # Load all cards from bulk json in database
    bulk_filepath = get_latest_bulk_file()
    with gzip.open(bulk_filepath, 'r') as bulk_file:
        # all_card_data = json.load(bulk_file)
        all_card_data = [json.loads(line) for line in bulk_file if line.strip()]

    # Create lookup of card images by name, alongside sets of lands and DFCs
    image_lookup = {}
    image_pipeline = [{'$match': {'$or': [{'legal_in_mainboard': True},
                                          {'legal_as_commander': True}]}},
                      {'$project': {'_id': 0, 'image_urls': 1, 'name': 1}}]
    for card in database.cards.aggregate(image_pipeline):
        image_lookup[normalize_name(card['name'])] = card['image_urls']
    lands = set()
    double_faced = set()
    for card in tqdm.tqdm(all_card_data, desc='Determine double faced cards'):
        if 'type_line' not in card:
            continue
        if 'Land' in card['type_line']:
            lands.add(card['name'])
        # Skip tokens
        if 'set_type' in card and card['set_type'] == 'token':
            continue
        # Double-faced cards
        if 'image_uris' not in card and 'card_faces' in card:
            double_faced.add(card['name'])

    # Generate a list of the commanders / commander pairs, along with their
    # image urls and cleaned names
    commander_pipeline = [{'$match': {'isLegal': True}},
                          {'$project': {'_id': 0, 'commanders': 1}}]
    commanders_list = {tuple(deck['commanders'])
                       for deck in database.decks.aggregate(commander_pipeline)}
    # Ensure commanders are unique (sort pairs)
    commanders_list = list(set(tuple(sorted(commanders))
                               for commanders in commanders_list))

    # Store all updated commander data
    commander_data = []
    # Record commander names and image URLs
    for commanders in tqdm.tqdm(commanders_list, desc="Commander Loop"):
        # TODO: Use the image lookup, don't bother directly querying the machine
        urls = []
        for card in commanders:
            urls.extend(database.cards.find_one({'name': card})['image_urls'])
        commander_data.append({'commanders': commanders, 'urls': urls})

    # Record all other commander statistics
    all_synergy_scores, popularity_scores, commander_counts, \
        color_popularity, commander_card_counts = get_all_scores(database)

    # Get color identities for commander filtering by color
    card_color_identities = get_card_color_identities(database)

    processed = 0  # Number of commanders processed
    commander_names = []
    for commander in tqdm.tqdm(commander_data, desc="Process the Commanders"):
        tqdm.tqdm.write(f'Updating: {commander}')
        # Store commander name
        commander_names.append(" ".join(commander['commanders']))
        # Store count of decks with commander
        commander['count'] = commander_counts[tuple(commander['commanders'])]

        # Store synergy scores
        commander['carddata'] = []
        synergy_scores = all_synergy_scores[tuple(commander['commanders'])]
        for card in synergy_scores:
            if normalize_name(card) in image_lookup:
                card_image = image_lookup[normalize_name(card)]
            else:
                raise Exception(f'{card} not in image_lookup')
            card_popularity = commander_card_counts[tuple(commander[
                'commanders'])][
                card]
            card_info = [card, synergy_scores[card], card_image,
                         card_popularity]
            commander['carddata'].append(card_info)
        # Sort cards by decreasing synergy scores
        commander['carddata'].sort(key=lambda info: -info[1])

        if len(commander['commanders']) == 1:
            commander['coloridentity'] = card_color_identities[commander[
                'commanders'][0]]
        else:
            commander['coloridentity'] = "".join(sorted(set(
                card_color_identities[commander['commanders'][0]] +
                card_color_identities[commander['commanders'][1]])))

        # Parse commanders and commanderstring (for database use)
        # Double faced commanders separated by '--'
        if (len(commander['commanders']) == 1
                and commander['commanders'][0] in double_faced):  # Handle DFCs
            print(commander['commanders'][0])
            commander['urls'] = image_lookup[commander['commanders'][0]]
            commander['commanders'] = commander['commanders'][0].split(" // ")
            commander['commanderstring'] = \
                "--".join(normalize_cardnames(commander['commanders']))
        else:
            commander['commanderstring'] = \
                "-".join(sorted(normalize_cardnames(commander['commanders'])))

        # Update user on processing status
        tqdm.tqdm.write(commander['commanderstring'])
        processed += 1
        tqdm.tqdm.write(f"{processed} / {len(commander_data)}")

    # Save commander names to file
    with open('frontend/commandernames.json', 'w') as commandernames_file:
        json.dump(commander_names, commandernames_file)

    # Prices (with type lines) are needed to choose which cards each
    # commander page displays, so generate them before commanders.json
    save_price_dictionary("frontend/_data/prices.json")

    add_types_to_price_dictionary("frontend/_data/prices.json", all_card_data)

    with open("frontend/_data/prices.json") as prices_file:
        prices = json.load(prices_file)

    # Keep only the cards commander_gen.liquid displays
    for commander in commander_data:
        commander['carddata'] = select_displayed_cards(commander['carddata'],
                                                       prices)

    # Sort commanders by decreasing count and save to file
    commander_data.sort(key=lambda commander: -commander['count'])
    with open('frontend/_data/commanders.json', 'w') as commanders_file:
        json.dump(commander_data, commanders_file)

    # Store color popularity (staple) information
    staples = []
    for card in color_popularity:
        if card not in lands:  # Skip lands
            staples.append([card, color_popularity[card][0],
                            image_lookup[normalize_name(card)], color_popularity[card][1]])
    # Save color popularity to file
    with open('frontend/_data/staples.json', 'w') as staples_file:
        json.dump(staples, staples_file)


# Card types in the order commander_gen.liquid checks them (first match wins)
DISPLAY_TYPES = ("Creature", "Instant", "Sorcery", "Land", "Enchantment",
                 "Artifact")
# The first TOP_CARDS cards are always shown; after that, up to
# CARDS_PER_TYPE more of each type in DISPLAY_TYPES
TOP_CARDS = 60
CARDS_PER_TYPE = 8


def select_displayed_cards(carddata: list, prices: dict) -> list:
    """
    Return the cards a commander page displays, in order.

    The page shows the first TOP_CARDS cards, then the next cards of each
    type in DISPLAY_TYPES until CARDS_PER_TYPE of that type have been shown
    (cards in the first TOP_CARDS count towards that limit). Cards matching
    none of the types are only shown in the first TOP_CARDS. A card's type is
    the first DISPLAY_TYPES entry contained in prices[name][4]; missing prices
    or type lines match no type.

    This selection used to happen inside commander_gen.liquid, which looped
    over every card for every commander and dominated the Eleventy build.

    :param carddata: card entries [name, synergy, images, popularity],
        sorted by decreasing synergy
    :param prices: the price dictionary written to frontend/_data/prices.json
    :return: the displayed subset of carddata, in the same order
    """
    shown_per_type = {card_type: 0 for card_type in DISPLAY_TYPES}
    displayed = []
    for index, card_info in enumerate(carddata):
        price_info = prices.get(card_info[0])
        type_line = None
        if isinstance(price_info, list) and len(price_info) > 4:
            type_line = price_info[4]
        card_type = None
        if isinstance(type_line, (str, list)):
            card_type = next((t for t in DISPLAY_TYPES if t in type_line),
                             None)

        if index < TOP_CARDS:
            displayed.append(card_info)
            if card_type is not None:
                shown_per_type[card_type] += 1
        elif (card_type is not None
              and shown_per_type[card_type] < CARDS_PER_TYPE):
            displayed.append(card_info)
            shown_per_type[card_type] += 1
    return displayed


def add_types_to_price_dictionary(path, all_card_data):
    with open(path, "r") as f:
        price_data = json.load(f)
        for card in all_card_data:
            card_name = card['name']
            card_type_line = card['type_line']

            if " — " in card_type_line:
                card_type_line = card_type_line.split(" — ")[0]

            if card_name not in price_data:
                continue
            price_data[card_name].append(card_type_line)

    with open(path, "w") as f:
        json.dump(price_data, f)


if __name__ == '__main__':
    main()
    # from backend.update import get_card_from_scryfall
    # print(get_card_from_scryfall("_____ Goblin"))
