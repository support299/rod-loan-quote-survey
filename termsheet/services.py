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
        "interest_rate": first("interest_rate"),
        "dscr": first("dscr"),
        "programs": first("available_programs"),
    }


def run(config, inputs):
    return engine.calculate(config, inputs)
