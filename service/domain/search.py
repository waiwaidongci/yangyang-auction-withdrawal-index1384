"""Search and facet snapshot terms without leaking suppressed lots or counts."""
from collections import Counter
from math import log1p

from .ledger import CATEGORIES, integer, text
from .projection import word_counts
from .snapshots import current_mask


def _query(data):
    raw = text(data.get("query"), "query", 160)
    keys = list(word_counts(raw))
    if not 1 <= len(keys) <= 12:
        raise ValueError("Query must contain one to twelve distinct terms.")
    operator = data.get("operator", "all")
    if operator not in ("all", "any"):
        raise ValueError("operator must be all or any.")
    category = data.get("category")
    if category is not None and (not isinstance(category, str) or category not in CATEGORIES):
        raise ValueError("Unknown category.")
    minimum = integer(data.get("min_cents", 0), "min_cents", 0, 100000000)
    maximum = integer(data.get("max_cents", 100000000), "max_cents", 0, 100000000)
    if maximum < minimum:
        raise ValueError("Estimate bounds are reversed.")
    order = data.get("order", "score")
    if order not in ("score", "estimate"):
        raise ValueError("order must be score or estimate.")
    return {"query": raw, "keys": keys, "operator": operator, "category": category,
            "min_cents": minimum, "max_cents": maximum, "order": order}


def _visible(snapshot, mask, requested):
    return {
        lot["lot_id"]: lot for lot in snapshot["lots"]
        if lot["lot_id"] not in mask and requested["min_cents"] <= lot["estimate_cents"] <= requested["max_cents"]
    }


def execute(db, snapshot, data, extra_mask=()):
    request = _query(data)
    limit = integer(data.get("limit", 20), "limit", 1, 100)
    mask = current_mask(db, snapshot) | set(extra_mask)
    available = _visible(snapshot, mask, request)
    ids, scores, words = _matches(snapshot["postings"], available, request)
    facets = Counter(available[key]["category"] for key in ids)
    if request["category"] is not None:
        ids = {key for key in ids if available[key]["category"] == request["category"]}
    if request["order"] == "score":
        ranked = sorted(ids, key=lambda key: (-scores[key], available[key]["estimate_cents"], key))
    else:
        ranked = sorted(ids, key=lambda key: (available[key]["estimate_cents"], -scores[key], key))
    return {"snapshot_id": snapshot["snapshot_id"], "total": len(ids),
            "items": [{**available[key], "score": round(scores[key], 8), "matched_terms": words[key]}
                      for key in ranked[:limit]], "category_counts": dict(sorted(facets.items()))}


def _matches(postings, allowed, requested):
    ids = set(allowed)
    scores = Counter()
    matched = {}
    for word in requested["keys"]:
        active = {key: value for key, value in postings.get(word, {}).items() if key in allowed}
        weight = log1p(len(allowed) / max(len(active), 1))
        for key, count in active.items():
            scores[key] += weight * count
            matched.setdefault(key, []).append(word)
        if requested["operator"] == "all":
            ids.intersection_update(active)
    if requested["operator"] == "any":
        ids.intersection_update(scores)
    return ids, scores, matched


def vocabulary(db, snapshot, data):
    raw = text(data.get("prefix"), "prefix", 80)
    terms = list(word_counts(raw))
    if len(terms) != 1 or len(terms[0]) < 2:
        raise ValueError("Supply one token at least two characters long.")
    limit = integer(data.get("limit", 10), "limit", 1, 50)
    mask = current_mask(db, snapshot)
    matching = []
    for term, lots in snapshot["postings"].items():
        if term.startswith(terms[0]):
            count = sum(lot not in mask for lot in lots)
            if count:
                matching.append({"term": term, "lot_count": count})
    matching.sort(key=lambda item: (-item["lot_count"], item["term"]))
    return {"snapshot_id": snapshot["snapshot_id"], "suggestions": matching[:limit]}


def inspect_visibility(db, snapshot, data):
    lot_ids = data.get("lot_ids")
    if not isinstance(lot_ids, list) or not 1 <= len(lot_ids) <= 50:
        raise ValueError("Provide between one and fifty lot identifiers.")
    from .ledger import key
    lot_ids = [key(value, "lot_id") for value in lot_ids]
    if len(set(lot_ids)) != len(lot_ids):
        raise ValueError("Audit request contains duplicate lot IDs.")
    inventory = {document["lot_id"] for document in snapshot["lots"]}
    blocked = current_mask(db, snapshot)
    return {"snapshot_id": snapshot["snapshot_id"],
            "visibility_checks": [{"lot_id": lot_id, "visible": lot_id in inventory and lot_id not in blocked}
                                  for lot_id in lot_ids]}


def compare_queries(db, before, after, samples):
    if not isinstance(samples, list) or not 1 <= len(samples) <= 100:
        raise ValueError("Provide one to one hundred query examples.")
    changes = []
    for query in samples:
        if not isinstance(query, dict):
            raise ValueError("Each comparison sample requires an explicit query object.")
        old = execute(db, before, query)
        new = execute(db, after, query)
        old_ids = [row["lot_id"] for row in old["items"]]
        new_ids = [row["lot_id"] for row in new["items"]]
        if old_ids != new_ids:
            changes.append({"query": query["query"], "before_ids": old_ids, "after_ids": new_ids})
    return {"changes": changes, "changed_queries": len(changes)}


def explain_lot(db, snapshot, lot_id, data):
    request = _query(data)
    mask = current_mask(db, snapshot)
    available = _visible(snapshot, mask, request)
    if lot_id not in available:
        return {"snapshot_id": snapshot["snapshot_id"], "lot_id": lot_id, "available": False}
    terms = []
    for word in request["keys"]:
        live = {key: value for key, value in snapshot["postings"].get(word, {}).items() if key in available}
        if lot_id in live:
            terms.append({"term": word, "document_frequency": len(live), "weight": live[lot_id],
                          "contribution": round(log1p(len(available) / len(live)) * live[lot_id], 8)})
    if request["category"] is not None and available[lot_id]["category"] != request["category"]:
        return {"snapshot_id": snapshot["snapshot_id"], "lot_id": lot_id, "available": True, "matches": False, "terms": []}
    matches = len(terms) == len(request["keys"]) if request["operator"] == "all" else bool(terms)
    total = sum(item["contribution"] for item in terms)
    return {"snapshot_id": snapshot["snapshot_id"], "lot_id": lot_id, "available": True,
            "terms": terms, "matches": matches, "score": round(total, 8)}
