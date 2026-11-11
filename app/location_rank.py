"""Read-time location ranking.

A structured location that names a country or region is down-ranked because
the role is probably limited to that market. The penalty is applied only when
the location names a known place and contains none of the open tokens
(``Worldwide``, ``Anywhere``, ``Global``, ``Africa``, ``EMEA``, ``Kenya`` by
default). It never hides a role and never changes the stored or displayed
match score.

Only the location string is inspected. Descriptions are deliberately ignored:
a body that mentions an office or a country does not restrict the role. The
place list is curated rather than generated, so ambiguous city-only values
(``Greater Montreal Metropolitan Area``) are left alone instead of guessed at.

Both the penalty and the open-token list can be overridden with environment
variables:

* ``JSEARCH_REGION_PENALTY`` - integer points, default ``20``
* ``JSEARCH_REGION_OPEN_TOKENS`` - comma-separated phrases, for example
  ``Worldwide,Anywhere,Global,Africa,EMEA,Kenya``
"""

import os
import re
from dataclasses import dataclass
from functools import lru_cache

DEFAULT_PENALTY = 20
DEFAULT_OPEN_TOKENS = ("worldwide", "anywhere", "global", "africa", "emea", "kenya")

PENALTY_ENV = "JSEARCH_REGION_PENALTY"
OPEN_TOKENS_ENV = "JSEARCH_REGION_OPEN_TOKENS"

# Countries, common English/local aliases, first-level administrative regions
# and supranational regions that show up in real location strings.
REGION_NAMES = frozenset({
    # Countries and aliases
    "afghanistan", "albania", "algeria", "andorra", "angola", "argentina",
    "armenia", "australia", "austria", "azerbaijan", "bahamas", "bahrain",
    "bangladesh", "barbados", "belarus", "belgium", "belize", "benin",
    "bhutan", "bolivia", "bosnia", "bosnia and herzegovina", "botswana",
    "brazil", "brasil", "brunei", "bulgaria", "burkina faso", "burundi",
    "cambodia", "cameroon", "canada", "cape verde", "central african republic",
    "chad", "chile", "china", "colombia", "comoros", "congo",
    "costa rica", "croatia", "cuba", "cyprus", "czechia", "czech republic",
    "denmark", "djibouti", "dominica", "dominican republic", "ecuador",
    "egypt", "el salvador", "equatorial guinea", "eritrea", "estonia",
    "eswatini", "ethiopia", "fiji", "finland", "france", "gabon", "gambia",
    "georgia", "germany", "deutschland", "ghana", "greece", "grenada",
    "guatemala", "guinea", "guinea bissau", "guyana", "haiti", "honduras",
    "hungary", "iceland", "india", "indonesia", "iran", "iraq", "ireland",
    "israel", "italy", "italia", "ivory coast", "côte d ivoire", "jamaica",
    "japan", "jordan", "kazakhstan", "kenya", "kiribati", "kosovo", "kuwait",
    "kyrgyzstan", "laos", "latvia", "lebanon", "lesotho", "liberia", "libya",
    "liechtenstein", "lithuania", "luxembourg", "madagascar", "malawi",
    "malaysia", "maldives", "mali", "malta", "marshall islands", "mauritania",
    "mauritius", "mexico", "méxico", "micronesia", "moldova", "monaco",
    "mongolia", "montenegro", "morocco", "mozambique", "myanmar", "namibia",
    "nauru", "nepal", "netherlands", "holland", "new zealand", "nicaragua",
    "niger", "nigeria", "north korea", "north macedonia", "norway", "oman",
    "pakistan", "palau", "palestine", "panama", "papua new guinea", "paraguay",
    "peru", "philippines", "poland", "polska", "portugal", "qatar", "romania",
    "russia", "rwanda", "saint kitts", "saint lucia", "saint vincent", "samoa",
    "san marino", "sao tome", "saudi arabia", "senegal", "serbia", "seychelles",
    "sierra leone", "singapore", "slovakia", "slovenia", "solomon islands",
    "somalia", "south africa", "south korea", "south sudan", "spain",
    "espana", "españa", "sri lanka", "sudan", "suriname", "sweden",
    "switzerland", "syria", "taiwan", "tajikistan", "tanzania", "thailand",
    "timor leste", "togo", "tonga", "trinidad and tobago", "tunisia",
    "turkey", "turkiye", "türkiye", "turkmenistan", "tuvalu", "uganda",
    "ukraine", "united arab emirates", "uae", "u a e", "united kingdom",
    "uk", "u k", "great britain", "britain", "england", "scotland", "wales",
    "northern ireland", "united states", "united states of america", "usa",
    "us", "u s", "u s a", "uruguay", "uzbekistan", "vanuatu", "vatican",
    "venezuela", "vietnam", "yemen", "zambia", "zimbabwe",

    # Regions and trade blocs
    "africa", "emea", "europe", "european union", "eu", "e u",
    "european economic area", "eea", "middle east", "mena", "asia",
    "southeast asia", "south asia", "east asia", "central asia", "oceania",
    "anz", "apac", "asia pacific", "asia pacific region", "latam",
    "latin america", "north america", "south america", "central america",
    "caribbean", "americas", "nordics", "scandinavia", "baltics", "balkans",
    "dach", "benelux", "iberia", "iberian peninsula", "gcc", "asean",
    "cee", "central and eastern europe", "western europe", "eastern europe",
    "northern europe", "southern europe", "sub saharan africa",
    "north africa", "west africa", "east africa", "southern africa",
    "central africa",

    # US states and the District of Columbia
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "hawaii", "idaho", "illinois",
    "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire",
    "new jersey", "new mexico", "new york", "north carolina", "north dakota",
    "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia",

    # Canadian provinces and territories
    "alberta", "british columbia", "manitoba", "new brunswick",
    "newfoundland", "newfoundland and labrador", "nova scotia", "ontario",
    "prince edward island", "quebec", "québec", "saskatchewan",
    "northwest territories", "nunavut", "yukon",

    # Australian states and territories
    "new south wales", "victoria", "queensland", "western australia",
    "south australia", "tasmania", "australian capital territory",
    "northern territory",
})


@dataclass(frozen=True)
class RankConfig:
    """Penalty and open-token phrases used by the read-time ranker."""

    penalty: int = DEFAULT_PENALTY
    open_tokens: tuple = DEFAULT_OPEN_TOKENS

    def __post_init__(self):
        if self.penalty < 0:
            object.__setattr__(self, "penalty", 0)
        tokens = tuple(
            token for token in (normalize_location(item) for item in self.open_tokens)
            if token
        )
        object.__setattr__(self, "open_tokens", tokens)


_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)
_SPACE_RE = re.compile(r"\s+")
_WORLDWIDE_RE = re.compile(r"world[\s-]*wide", re.IGNORECASE)


def normalize_location(value):
    """Case-fold and flatten a location into space-separated words."""
    text = str(value or "").casefold().replace("&", " and ")
    text = _WORLDWIDE_RE.sub("worldwide", text)
    text = _NON_WORD_RE.sub(" ", text)
    return _SPACE_RE.sub(" ", text).strip()


def _phrase_pattern(phrases):
    ordered = sorted({phrase for phrase in phrases if phrase}, key=len, reverse=True)
    if not ordered:
        return None
    body = "|".join(re.escape(phrase) for phrase in ordered)
    return re.compile(r"(?:^| )(?:" + body + r")(?: |$)")


_REGION_PATTERN = _phrase_pattern(REGION_NAMES)


@lru_cache(maxsize=32)
def _open_pattern(tokens):
    return _phrase_pattern(tokens)


def config_from_env(environ=None):
    """Read the optional penalty and open-token overrides from the environment."""
    source = os.environ if environ is None else environ

    penalty = DEFAULT_PENALTY
    raw = str(source.get(PENALTY_ENV, "") or "").strip()
    if raw:
        try:
            penalty = max(0, int(raw))
        except ValueError:
            pass

    tokens = DEFAULT_OPEN_TOKENS
    raw = str(source.get(OPEN_TOKENS_ENV, "") or "").strip()
    if raw:
        parsed = tuple(part.strip() for part in raw.split(",") if part.strip())
        if parsed:
            tokens = parsed
    return RankConfig(penalty=penalty, open_tokens=tokens)


def is_region_restricted(location, config=None):
    """True when a location names a place and has no open token."""
    text = normalize_location(location)
    if not text:
        return False
    config = config or config_from_env()
    if config.open_tokens:
        pattern = _open_pattern(config.open_tokens)
        if pattern is not None and pattern.search(text):
            return False
    return _REGION_PATTERN is not None and _REGION_PATTERN.search(text) is not None


def rank_score(score, location, config=None):
    """Return ``(rank_score, region_restricted)`` without changing the match score."""
    config = config or config_from_env()
    try:
        value = int(score or 0)
    except (TypeError, ValueError):
        value = 0
    restricted = is_region_restricted(location, config)
    return (value - config.penalty if restricted else value), restricted
