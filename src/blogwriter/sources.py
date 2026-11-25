"""Where a page comes from, and how far to trust it. The spec asks the research agent to prefer
government, research and nutrition-institute sources; some sites aren't sources at all.

The tier goes by the site's domain. That's a heuristic: a .gov.in page can be a press release, a
journal can print a weak study, a brand's blog can be right. It decides what the research agent
sees first and what the brief shows beside each fact; a person still spot-checks."""

from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

Kind = Literal["government", "research", "institute", "university", "health", "other", "blocked"]
# 1 is the most trusted. Blocked sites have no tier: they aren't read.
TIERS: dict[Kind, int] = {
    "government": 1,
    "research": 1,
    "institute": 1,
    "university": 2,
    "health": 2,
    "other": 3,
}

# Matched against the host and each of its parent domains, the most specific first, so
# hsph.harvard.edu (an institute) wins over .edu (a university).
DOMAINS: dict[str, Kind] = {
    # Governments and intergovernmental bodies. FSSAI, ICMR, PIB and the ministries are .gov.in
    # or .nic.in; PubMed, PMC and MedlinePlus are .gov.
    **dict.fromkeys(
        ["gov", "gov.in", "nic.in", "gov.uk", "gov.au", "gc.ca", "europa.eu", "who.int",
         "fao.org", "nhs.uk"],
        "government",
    ),
    # Journals and their publishers.
    **dict.fromkeys(
        ["doi.org", "sciencedirect.com", "springer.com", "nature.com", "thelancet.com",
         "bmj.com", "cochranelibrary.com", "wiley.com", "tandfonline.com", "frontiersin.org",
         "plos.org", "jamanetwork.com", "oup.com", "cambridge.org", "biomedcentral.com",
         "sagepub.com", "mdpi.com", "ijmr.org.in"],
        "research",
    ),
    # Nutrition and food research institutes. .res.in is India's research institutes: ICMR's
    # National Institute of Nutrition (nin.res.in), CSIR-CFTRI.
    **dict.fromkeys(
        ["res.in", "icar.org.in", "icrisat.org", "cgiar.org", "ifpri.org", "hsph.harvard.edu",
         "eatright.org", "nutrition.org.uk"],
        "institute",
    ),
    **dict.fromkeys(["edu", "ac.in", "edu.in", "ac.uk", "edu.au"], "university"),
    **dict.fromkeys(
        ["mayoclinic.org", "clevelandclinic.org", "hopkinsmedicine.org", "msdmanuals.com"],
        "health",
    ),
    # Not sources: social media and video (no checkable text), forums, and shops (product
    # listings). They fill a search's results for recipe topics.
    **dict.fromkeys(
        ["facebook.com", "instagram.com", "x.com", "twitter.com", "threads.net", "tiktok.com",
         "youtube.com", "youtu.be", "pinterest.com", "reddit.com", "quora.com", "linkedin.com",
         "amazon.in", "amazon.com", "flipkart.com", "bigbasket.com", "jiomart.com",
         "blinkit.com", "swiggy.com", "zeptonow.com", "meesho.com", "indiamart.com"],
        "blocked",
    ),
}  # fmt: skip

# Parameters that only track the click; dropped so the same page has one URL.
_TRACKING = ("utm_", "fbclid", "gclid", "msclkid", "mc_cid", "mc_eid", "srsltid")


def normalize(url: str) -> str:
    """The URL a page is known by: scheme and host in lower case, no default port, no
    fragment, no tracking parameters, no login. ValueError if it isn't a URL with a host."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").rstrip(".")
    if not parts.scheme or not host:
        raise ValueError(f"not a URL with a host: {url!r}")
    scheme = parts.scheme.lower()
    port = parts.port  # ValueError if it isn't a number
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != {"http": 80, "https": 443}.get(scheme):
        netloc += f":{port}"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith(_TRACKING)]  # fmt: skip
    return urlunsplit((scheme, netloc, parts.path or "/", urlencode(query), ""))


def classify(url: str) -> Kind:
    labels = (urlsplit(url).hostname or "").rstrip(".").split(".")
    for i in range(len(labels)):
        if (kind := DOMAINS.get(".".join(labels[i:]))) is not None:
            return kind
    return "other"


def tier(kind: Kind) -> int | None:
    return TIERS.get(kind)


# Searches for evidence run once per group, so tier-1 sites fill the results: in Topic 3's trial,
# plain queries found 3 tier-1 pages in 24. A group is an OR of "site:" filters, so it stays
# short: India's government and research institutes (ICMR-NIN, FSSAI, Eat Right India, the
# ministries), and international health research (PubMed Central, WHO, FAO).
SITE_GROUPS: dict[str, tuple[str, ...]] = {
    "india": ("gov.in", "nic.in", "res.in"),
    "research": ("nih.gov", "who.int", "fao.org"),
}
