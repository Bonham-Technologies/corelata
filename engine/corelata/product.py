"""Corelata as the shared package bonham-keel sees it (CRL-3, R-CRL3-12): every name the shared
code would otherwise hard-code, built once and passed in."""

from bonham_keel.product import Product

PRODUCT = Product.named("corelata", "Corelata")
