"""Registered public oil & gas data connectors."""

from __future__ import annotations

# Imports drive connector registration via @base.register (see docs/adr/0007).
from ogprod.sources import argentina as argentina
from ogprod.sources import brazil as brazil
from ogprod.sources import colombia as colombia
from ogprod.sources import denmark as denmark
from ogprod.sources import guyana as guyana
from ogprod.sources import italy as italy
from ogprod.sources import mexico as mexico
from ogprod.sources import netherlands as netherlands
from ogprod.sources import norway as norway
from ogprod.sources import uk as uk
from ogprod.sources import us_ak as us_ak
from ogprod.sources import us_gom as us_gom
from ogprod.sources.base import (
    DownloadResult,
    KnownGap,
    RemoteFile,
    Source,
    available,
    get,
    register,
)

__all__ = [
    "DownloadResult",
    "KnownGap",
    "RemoteFile",
    "Source",
    "argentina",
    "available",
    "brazil",
    "colombia",
    "denmark",
    "get",
    "guyana",
    "italy",
    "mexico",
    "netherlands",
    "norway",
    "register",
    "uk",
    "us_ak",
    "us_gom",
]
