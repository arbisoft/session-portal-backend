"""Event slugs are allocated before insertion by Event.save."""


def set_slug_on_create(**kwargs):
    """Compatibility for code disconnecting the retired signal."""
