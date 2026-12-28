"""Nightly export. Each supplier owns its own SKU namespace."""


def publish(suppliers):
    return {sku: (supplier, price)
            for supplier, items in suppliers.items()
            for sku, price in items.items()}


def price_for(index, supplier, sku):
    owner, price = index[sku]
    return price if owner == supplier else None
