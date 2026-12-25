#!/usr/bin/env python3
"""A2 seed generator (deterministic).

Produces a reproducible Bookstore catalog snapshot under WS/seed_data/:
  * books.json        - catalog seed (256 books / 8 categories, Zipf popularity)
  * bestsellers.json  - initial Bookstore-Bestsellers ladder (12 rows, low counts)
  * users.json        - deterministic load/test accounts (registered through the public API)
  * search_terms.json - long-tail query vocabulary with Zipf sampling weights
  * seed_manifest.json- table -> file mapping, key schema, id segments, hash stamp

Determinism: no wall-clock input, fixed PRNG seed. Re-running this script byte-reproduces
every artifact (seed_digest in the manifest lets A4/A5 prove the snapshot is intact).
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEED = 20261225
N_BOOKS = 256
N_USERS = 64
USER_PASSWORD = "Bench#2026pw"
BOOK_FIELDS = ("id", "name", "author", "category", "price", "rating", "cover")

CATEGORIES: dict[str, dict[str, float]] = {
    # category: (share of catalog, popularity weight for search/category traffic)
    "programming": {"share": 0.22, "pop": 1.00},
    "database": {"share": 0.14, "pop": 0.80},
    "cloud-architecture": {"share": 0.13, "pop": 0.70},
    "devops": {"share": 0.11, "pop": 0.60},
    "security": {"share": 0.11, "pop": 0.55},
    "ai-ml": {"share": 0.13, "pop": 0.90},
    "systems": {"share": 0.08, "pop": 0.45},
    "computer-history": {"share": 0.08, "pop": 0.35},
}

# Title vocabulary: adjective x subject x qualifier -> genuinely multi-keyword names so the
# long-tail search traffic is spread over hundreds of distinct tokens instead of a few repeats.
TITLE_A = [
    "Practical", "Effective", "Modern", "Advanced", "Essential", "Real-World", "Internals of",
    "Mastering", "Foundations of", "Designing", "Scaling", "Securing", "Profiling", "Rethinking",
    "Minimal", "Resilient", "Observability-Driven", "Cost-Aware", "Event-Driven", "Concurrency-Safe",
]
TITLE_B = {
    "programming": ["JavaScript", "TypeScript", "Node.js", "Go", "Rust", "Python", "Java", "C++",
                    "Kotlin", "Elixir", "Functional Programming", "Compilers", "Scripting", "Algorithms"],
    "database": ["DynamoDB", "PostgreSQL", "LSM Trees", "Query Optimizers", "Transactions",
                 "Sharding", "Index Design", "Data Modeling", "Replication", "OLAP Cubes"],
    "cloud-architecture": ["Serverless", "Microservices", "Event Sourcing", "Cell Architecture",
                           "API Gateways", "Load Balancing", "Multi-Region Failover", "Edge Caching",
                           "Backpressure", "Twelve-Factor Services"],
    "devops": ["CI/CD", "Infrastructure as Code", "Kubernetes", "Deployment Pipelines", "Release Engineering",
               "Runbooks", "Chaos Testing", "GitOps", "Observability", "SLO Design"],
    "security": ["Zero Trust", "JWT Hardening", "Threat Modeling", "Secrets Management",
                 "Supply Chain", "OWASP Risks", "Encryption at Rest", "Identity Federation",
                 "Audit Logging", "Penetration Testing"],
    "ai-ml": ["Transformers", "Vector Search", "Model Serving", "Feature Stores", "Embeddings",
              "Gradient Descent", "MLOps", "Fine-Tuning", "Inference Cost", "Recommendation Engines"],
    "systems": ["Operating Systems", "File Systems", "Memory Models", "Kernel Bypass", "Storage Stacks",
                "CPU Caches", "Networking Stacks", "Distributed Clocks"],
    "computer-history": ["Store-and-Forward", "Time-Sharing", "ARPANET", "Mainframe Era",
                         "Personal Computing", "Open Source Movement", "Hypertext", "Batch Processing"],
}
TITLE_C = [
    "in Production", "at Scale", "from Scratch", "A Field Guide", "Patterns and Anti-Patterns",
    "The Long Way Home", "with Real Telemetry", "Lessons from Outages", "Deep Dive", "Playbook",
    "Handbook", "Case Studies", "Notes for Engineers", "Beyond the Happy Path",
]

AUTHORS = [
    "Nicholas C. Zakas", "BYVoid", "Randal E. Bryant", "Robert C. Martin", "Erich Gamma",
    "Martin Kleppmann", "Adrian Colyer", "Cindy Sridharan", "Kelsey Hightower", "Marc Brooker",
    "Huxhorn Zhao", "Priya Raghavan", "Lena Fischer", "Tomás Delgado", "Yuki Tanaka",
    "Sofia Ndiaye", "Ivan Petrov", "Grace Okafor", "Daniel Winter", "Mei-Ling Chen",
    "Rafael Costa", "Amara Singh", "Jonas Berg", "Nora Halvorsen", "Peter Naur",
    "Barbara Liskov", "Leslie Lamport", "Pat Helland", "Werner Vogels", "Irene Zhang",
]


def _zipf_weights(n: int, s: float = 1.15) -> list[float]:
    raw = [1.0 / ((i + 1) ** s) for i in range(n)]
    total = sum(raw)
    return [w / total for w in raw]


def build_books() -> list[dict]:
    rng = random.Random(SEED)
    cat_names = list(CATEGORIES)
    cat_weights = [CATEGORIES[c]["share"] for c in cat_names]
    s = sum(cat_weights)
    cat_weights = [w / s for w in cat_weights]
    books: list[dict] = []
    used: set[tuple[str, str]] = set()
    for idx in range(1, N_BOOKS + 1):
        category = rng.choices(cat_names, weights=cat_weights, k=1)[0]
        for _ in range(400):
            name = f"{rng.choice(TITLE_A)} {rng.choice(TITLE_B[category])} {rng.choice(TITLE_C)}"
            if (name, category) not in used:
                used.add((name, category))
                break
        else:
            name = f"{rng.choice(TITLE_A)} {rng.choice(TITLE_B[category])} {idx:03d}"
        author = rng.choice(AUTHORS)
        price = round(rng.uniform(9.9, 189.9), 2)
        rating = round(rng.uniform(3.1, 5.0), 1)
        books.append({
            "id": f"book-{idx:03d}",
            "name": name,
            "author": author,
            "category": category,
            "price": price,
            "rating": rating,
            "cover": f"https://covers.bench.local/{category}/{idx:03d}.jpg",
        })
    return books


def build_search_terms(books: list[dict]) -> list[dict]:
    """Long-tail vocabulary.

    Sampling weight is proportional to catalog breadth of the term (`hits ** 0.6`, i.e. a
    realistic Zipf-ish head) instead of a hand-picked head term, so no single query keyword can
    dominate the mix and warm a cache on behalf of the whole category: the top term stays < 6%
    of search traffic while ~140 distinct keywords form the tail.
    """
    rng = random.Random(SEED + 7)
    pool: dict[str, int] = {}
    for b in books:
        for token in (b["category"], b["author"].split()[-1], b["name"].split()[0]):
            pool[token.lower()] = pool.get(token.lower(), 0) + 1
        for word in b["name"].split():
            w = word.strip(",.:;'()").lower()
            if len(w) >= 4:
                pool[w] = pool.get(w, 0) + 1
    # deterministic ordering, then keep a representative slice of the vocabulary
    terms = sorted(k for k, v in pool.items() if v >= 1 and not k.isdigit())
    rng.shuffle(terms)
    terms = terms[:140]
    hits = {t: 0 for t in terms}
    for b in books:
        blob = f'{b["name"]} {b["author"]} {b["category"]}'.lower()
        for t in terms:
            if t in blob:
                hits[t] += 1
    terms = [t for t in terms if hits[t] > 0]
    raw = [(t, (hits[t] ** 0.6) * rng.uniform(0.75, 1.25)) for t in terms]
    total = sum(v for _, v in raw)
    out = [{"q": t, "weight": round(v / total, 6), "catalog_hits": hits[t]} for t, v in raw]
    out.sort(key=lambda o: -o["weight"])
    drift = round(1.0 - sum(o["weight"] for o in out), 6)
    out[-1]["weight"] = round(out[-1]["weight"] + drift, 6)
    return out


def build_bestsellers(books: list[dict]) -> list[dict]:
    """Small, LOW ladder so that a canary order with a monotonic high salesCount always
    surfaces inside the Top-20 that GET /api/bestsellers returns."""
    rng = random.Random(SEED + 11)
    chosen = rng.sample(books, 12)
    counts = [500, 900, 1400, 2000, 2600, 3100, 3600, 4000, 4300, 4600, 4800, 5000]
    return [{"bookId": b["id"], "salesCount": c} for b, c in zip(chosen, counts)]


def build_users() -> list[dict]:
    return [
        {
            "userId": f"seed-user-{i:03d}",
            "email": f"rsi-user-{i:03d}@bench.local",
            "password": USER_PASSWORD,
            "name": f"Bench Shopper {i:03d}",
        }
        for i in range(1, N_USERS + 1)
    ]


def _digest(payloads: list[tuple[str, object]]) -> str:
    h = hashlib.sha256()
    for name, obj in payloads:
        h.update(name.encode("utf-8"))
        h.update(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return h.hexdigest()[:16]


def main() -> None:
    books = build_books()
    users = build_users()
    bestsellers = build_bestsellers(books)
    search_terms = build_search_terms(books)

    cat_counts: dict[str, int] = {}
    for b in books:
        cat_counts[b["category"]] = cat_counts.get(b["category"], 0) + 1
    est_catalog_kb = round(sum(len(json.dumps(b)) for b in books) / 1024.0, 2)

    manifest = {
        "app_id": "bookstore",
        "generator": "seed_data/generate_seed.py",
        "prng_seed": SEED,
        "seed_digest": _digest([("books", books), ("users", users), ("bestsellers", bestsellers),
                                ("search_terms", search_terms)]),
        "tables": {
            "Bookstore-Books": {
                "file": "books.json",
                "pk": "id (S)",
                "gsi": "category-index: category (S) HASH, ALL projection",
                "count": len(books),
                "seed_mode": "overwrite_put",
            },
            "Bookstore-Bestsellers": {
                "file": "bestsellers.json",
                "pk": "bookId (S)",
                "count": len(bestsellers),
                "seed_mode": "clear_then_put",
                "note": "salesCount ladder kept <= 5000 so canary orders (qty >= 1e9, monotonic) land in Top-20",
            },
            "Bookstore-Users": {
                "file": "users.json",
                "pk": "userId (S)",
                "gsi": "email-index: email (S) HASH, ALL projection",
                "count": len(users),
                "seed_mode": "http_register_idempotent",
                "note": "password hashes must be produced by the app itself (bcryptjs), hence HTTP register",
            },
            "Bookstore-Cart": {"pk": "customerId (S) + bookId (S)", "seed_mode": "clear"},
            "Bookstore-Orders": {"pk": "customerId (S) + orderId (S)", "seed_mode": "clear"},
        },
        "id_segments": {
            "detail": "book-001..book-256 (whole catalog, long-tail sampling for GET /api/books/{id})",
            "cart": "book-001..book-080 (cart_add / cart_update / cart_remove fixtures)",
            "checkout": "book-081..book-200 (POST /api/orders payloads; disjoint from cart segment so "
                        "checkout-driven cart deletes never turn cart reads into empty 404s)",
            "probe": "probe-<label>-<seq> synthetic ids used only by async canary trigger_pool fixtures "
                     "(POST /api/orders does not validate book existence, and Bestsellers is keyed by bookId)",
        },
        "catalog_stats": {
            "books": len(books),
            "categories": cat_counts,
            "approx_get_books_payload_kb": est_catalog_kb,
            "distinct_search_terms": len(search_terms),
            "head_term_share": round(sum(t["weight"] for t in search_terms[:5]), 4),
            "tail_term_share": round(sum(t["weight"] for t in search_terms[40:]), 4),
        },
        "reset": {
            "script": "seed_data/reset_seed.py",
            "strategy": "snapshot_restore",
            "usage": "python seed_data/reset_seed.py --base-url <URL> [--skip-users] [--tables Books,Cart,...]",
        },
    }

    _write("books.json", books)
    _write("users.json", users)
    _write("bestsellers.json", bestsellers)
    _write("search_terms.json", search_terms)
    _write("seed_manifest.json", manifest)
    print(json.dumps({
        "books": len(books), "users": len(users), "bestsellers": len(bestsellers),
        "search_terms": len(search_terms), "seed_digest": manifest["seed_digest"],
        "approx_get_books_payload_kb": est_catalog_kb, "categories": cat_counts,
        "zero_hit_terms_dropped": True,
    }, indent=2))


def _write(name: str, payload: object) -> None:
    (HERE / name).write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
