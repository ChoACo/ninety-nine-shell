"""Core services for the Ninety-Nine seller desktop application."""
try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except (ImportError, RuntimeError):
    # HEIC remains optional in source-only developer setups.
    pass
