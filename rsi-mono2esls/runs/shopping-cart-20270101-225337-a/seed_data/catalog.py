"""Reproducible native product records and stable, benchmark-only login fixtures."""
from decimal import Decimal

DEPARTMENTS = {
    "outdoors": ("camp", "trail", "bottle", "lantern", "pack", "picnic", "rain", "trek"),
    "kitchen": ("bake", "mug", "grill", "knife", "spice", "brew", "pan", "glass"),
    "office": ("pen", "desk", "paper", "lamp", "cable", "case", "clip", "board"),
    "fitness": ("run", "band", "ball", "mat", "rope", "yoga", "ride", "swim"),
    "home": ("linen", "light", "brush", "soap", "basket", "plant", "clock", "rug"),
    "craft": ("paint", "bead", "fabric", "sew", "clay", "ink", "wood", "tool"),
    "garden": ("seed", "pot", "soil", "hose", "glove", "rake", "herb", "shelf"),
    "travel": ("pouch", "roll", "map", "tag", "wrap", "lock", "kit", "bag"),
}
VARIANTS = ("Essential", "Studio", "Compact", "Standard", "Plus", "Special Edition")
CONTRACT_IDS = tuple(f"rsi-contract-{name}" for name in ("crud", "migrate", "security", "strict"))
SEED_ACCOUNT_PREFIX = "rsi-seed-"
FIXTURE_ACCOUNT_PREFIX = "rsi-fixture-"
LOAD_ACCOUNT_PREFIX = "rsi-load-"


def products():
    for category, words in DEPARTMENTS.items():
        for i, word in enumerate(words):
            for j, variant in enumerate(VARIANTS):
                cents = 475 + i * 280 + j * 151 + len(category) * 109
                yield {"id": f"rsi-{category}-{word}-{j + 1:02}", "name": f"{word.title()} {variant}",
                       "description": f"{variant} {word} for {category}; keywords {category} {word} {variant.lower()}.",
                       "category": category, "price": Decimal(cents) / 100}
    for sku in CONTRACT_IDS:
        yield {"id": sku, "name": "Contract Fixture", "description": "Reserved oracle SKU",
               "category": "contract", "price": Decimal("9.95")}
    # Keep point-to-point write working sets invariant for standard canary windows.
    # Longer windows can borrow additional distinct SKUs from the catalog tail.
    for index in range(96):
        yield {"id": f"rsi-beacon-{index:03}", "name": f"Canary Fixture {index:03}",
               "description": "Reserved for isolated aggregate-delta probes", "category": "canary",
               "price": Decimal("5.25")}


def login_accounts(password):
    return [{"username": f"{SEED_ACCOUNT_PREFIX}{i:03}", "password": password} for i in range(64)]
