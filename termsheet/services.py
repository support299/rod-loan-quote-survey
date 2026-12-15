import copy

from django.db import transaction

from . import engine
from .models import Product, ProductVersion
from .products import SOURCE_NOTES, default_products


def publish(product, config, user=None, note=""):
    """Save config as the product's next version (a new row in the change log)."""
    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=product.pk)
        last = product.versions.order_by("-version").first()
        product.version = (last.version + 1) if last else 1
        product.config = config
        product.updated_by = user
        product.save()
        ProductVersion.objects.create(product=product, version=product.version, config=copy.deepcopy(config),
                                      note=note[:500], created_by=user)
    return product


def with_rename_memory(restored, current):
    """
    Same rule as withRenameMemory in the frontend (src/lib/keys.js): a config going back to older
    keys keeps the later renames, turned around where it uses the old key again, so saved term sheets
    keep their values.
    """
    row_keys = {r.get("key") for _s, r in engine.iter_rows(restored) if r.get("kind") != "section" and r.get("key")}
    mapping = dict(restored.get("renamed_keys") or {})
    for old, now in ((current or {}).get("renamed_keys") or {}).items():
        if old in row_keys and now not in row_keys:
            mapping[now] = old
        elif old not in row_keys:
            mapping[old] = now
    for k in list(mapping):
        to = mapping[k]
        for _ in range(20):
            if to not in mapping or mapping[to] == to:
                break
            to = mapping[to]
        mapping[k] = to
    mapping = {k: v for k, v in mapping.items() if k not in row_keys and k != v}
    restored = dict(restored)
    if mapping:
        restored["renamed_keys"] = mapping
    else:
        restored.pop("renamed_keys", None)
    return restored


def seed_products(reset=False, user=None):
    """Create the 6 calculators from products.py. Existing ones are left alone unless reset."""
    created, reset_keys = [], []
    for spec in default_products():
        product = Product.objects.filter(key=spec["key"]).first()
        if product and not reset:
            continue
        config = copy.deepcopy(spec["config"])
        config["source_notes"] = SOURCE_NOTES
        config["sample"] = spec["sample"]
        if product is None:
            product = Product.objects.create(key=spec["key"], name=spec["name"], family=spec["family"],
                                             description=spec["description"], source_file=spec["source_file"],
                                             sort=spec["sort"], config={}, version=0)
            publish(product, config, user, note=f"Imported from {spec['source_file']}")
            created.append(spec["key"])
        else:
            config = with_rename_memory(config, product.config)
            product.name, product.family = spec["name"], spec["family"]
            product.description, product.source_file, product.sort = spec["description"], spec["source_file"], spec["sort"]
            product.save()
            publish(product, config, user, note=f"Reset to the Excel defaults ({spec['source_file']})")
            reset_keys.append(spec["key"])
    return created, reset_keys


def summary_from(result):
    """A few headline numbers for the saved quotes list."""
    v = result.get("values", {})

    def first(*keys):
        for k in keys:
            if v.get(k) not in (None, "", " "):
                return v[k]
        return None

    return {
        "property": first("property_address"),
        "borrower": first("borrower", "guarantor"),
        "loan_amount": first("loan_amount", "total_loan"),
        "interest_rate": first("note_rate", "interest_rate"),  # after any rate buydown
        "dscr": first("dscr"),
        "programs": first("available_programs"),
    }


def carry_inputs(config, inputs):
    """
    Inputs saved under an older version, moved to keys renamed since then.
    config["renamed_keys"] = {old key: current key}, kept by the formula editor when a published key
    is renamed. A value already under the current key wins.
    """
    inputs = dict(inputs or {})
    for old, new in ((config or {}).get("renamed_keys") or {}).items():
        if old in inputs and old != new:
            value = inputs.pop(old)
            if inputs.get(new) in (None, ""):
                inputs[new] = value
    return inputs


def run(config, inputs):
    return engine.calculate(config, inputs)
