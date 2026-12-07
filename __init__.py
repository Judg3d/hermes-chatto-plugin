"""Hermes plugin entry point; importing the package has no runtime side effects."""


def register(ctx):
    from .adapter import register as register_adapter

    register_adapter(ctx)


__all__ = ["register"]
