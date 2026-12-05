from minihci.config import Settings

_DEST = {"primary": "dr", "dr": "primary"}


def dest_site_for(source_site: str) -> str:
    """The replication destination follows the source site (D-041)."""
    try:
        return _DEST[source_site]
    except KeyError:
        raise ValueError(f"unknown site: {source_site!r}") from None


def replica_root(settings: Settings, dest_site: str) -> str:
    if dest_site == "dr":
        return settings.dr_root
    if dest_site == "primary":
        return settings.primary_replica_root
    raise ValueError(f"unknown site: {dest_site!r}")
