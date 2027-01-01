"""Reproducible 384-title catalog; no sample pages, external assets or test suites."""
from decimal import Decimal

CATEGORIES = {
    'programming': ('Python', 'JavaScript', 'Rust', 'Databases'),
    'systems': ('Networking', 'Compilers', 'Storage', 'Operating Systems'),
    'mathematics': ('Algebra', 'Geometry', 'Probability', 'Calculus'),
    'science': ('Astronomy', 'Ecology', 'Oceanography', 'Optics'),
    'history': ('Archives', 'Silk Road', 'Renaissance', 'Cartography'),
    'literature': ('Poetry', 'Translation', 'Drama', 'Short Fiction'),
    'art': ('Watercolor', 'Printmaking', 'Typography', 'Photography'),
    'cooking': ('Baking', 'Fermentation', 'Spices', 'Pastry'),
    'travel': ('Railways', 'City Walks', 'Cycling', 'Summits'),
    'design': ('Research', 'Accessibility', 'Prototyping', 'Information Design'),
    'business': ('Operations', 'Negotiation', 'Markets', 'Strategy'),
    'fiction': ('Mystery', 'Speculative', 'Adventure', 'Historical'),
}
FIRST = ('Avery', 'Morgan', 'Mina', 'Noor', 'Ada', 'Jules', 'River', 'Inez', 'Tariq', 'Rosa', 'Finn', 'Ellis')
LAST = ('Chen', 'Patel', 'Ramos', 'Lee', 'Okafor', 'Ward', 'Rossi', 'Martin')
FORMATS = ('Field Guide', 'Workshop', 'Reader', 'Handbook', 'Atlas', 'Essays', 'Primer', 'Workbook')
CATALOG_SIZE = len(CATEGORIES) * 4 * len(FORMATS)


def catalog():
    for group, (category, topics) in enumerate(CATEGORIES.items()):
        for edition, style in enumerate(FORMATS):
            for topic_idx, topic in enumerate(topics):
                i = group * 32 + edition * 4 + topic_idx
                sku = f'AtlasTitle{i + 1:04d}'
                yield {
                    'id': f'rsi-a2-book-{i + 1:04d}',
                    'name': f'{topic} {style} / {sku}',
                    'author': f'{FIRST[(group + edition) % len(FIRST)]} {LAST[(topic_idx + edition) % len(LAST)]}',
                    'category': category,
                    'price': Decimal(850 + (i * 347 % 7750)) / 100,
                    'rating': Decimal(33 + (i * 7 % 18)) / 10,
                    'cover': '',
                }
