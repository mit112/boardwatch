"""Versioned location catalog: place tokens to ISO-3 countries, plus per-country POSITIVE packs.

DATA, not logic: adding a state, country, city, or region here changes classification without
touching the resolver (`location_gate.resolve_countries`). Two halves (DESIGN-T183 B2):

- the TOKEN MAP — foreign country names, cities, macro-regions and ISO alpha-3 codes, each
  mapped to the countries it names. Universal: it holds no view on which countries count.
- the POSITIVE PACKS — one `CountryPack` per country whose own signals (subdivision codes and
  names, postal codes, cities) must be read BEFORE or AFTER the token map. Only the `usa` pack
  ships; a pack for any other country is the tenant's data, not ours.

The curation rules below were written from the US point of view, because the `usa` pack was the
first one: they are that pack's namesake rules, and a pack for another country needs its own.

Curation rule for the city sets: **only unambiguous names.** A city name shared between the US
and abroad (Paris TX / France, Cambridge MA / UK, Dublin OH / Ireland, San Jose CA / Costa
Rica, Naples FL / Italy) is left OUT of both sets, so a state/country suffix disambiguates it
rather than a bare token guessing wrong. That is why the classifier can read "Paris, TX" as US
and "Paris, France" as non-US.

The rule bites hardest on names a review is tempted to "complete". These were each considered
for `NON_US_CITIES` and DELIBERATELY REJECTED, because every one has a real US town a posting
could plausibly name: **Dublin** (OH, CA), **Limerick** (PA, ME), **Birmingham** (AL, MI),
**Uxbridge** (MA), **Abingdon** (VA, MD), **Cambridge** (MA), **Warren** (MI, OH, NJ),
**Ontario** (CA), **Valencia** (CA), **Moscow** (ID), **Zwolle** (LA), **Best** (an English
word). Leaving them out costs real foreign postings — 23 Irish `Dublin` roles stay in the pool
— and that is the accepted price: the gate must never silently delete a US role (D-251).
Do not add them without a country suffix doing the work instead.

"Plausibly" is the operative word, and it means a US namesake that could realistically appear
as a job location, not merely one that exists in a gazetteer. `Warren` is out because Warren MI
is GM's headquarters; `Dublin` because Dublin OH is Cardinal Health's. `Milano` is IN despite
Milano TX existing, because that is a Milam County hamlet of a few hundred people with no
employer, while Milano is how Italian-sourced ATS feeds spell Milan. Apply the same test to
anything added later: name the US employer the token would cost you. If you cannot, it is safe;
if you can, leave it out. (`Zwolle` is out on caution rather than this test — Zwolle LA is also
a hamlet, so it could be admitted, but nothing in the corpus needs it.)
"""

from __future__ import annotations

from dataclasses import dataclass

# Bump when any set below changes, so a downstream cache or report can detect drift.
# 8: tianjin and chongqing, the two direct-administered municipalities CITIES_BY_ISO3 lacked
# (beijing and shanghai were already in), and the 17 provincial capitals it lacked, all CHN. The
# run-474 audit found "Tianjin, Tianjin" reading `unknown` and passing the location filter; the
# store held 35 such strings (bare "Tianjin", "Shenyang", "Urumqi" ...), none naming a US place.
# A municipality is its own province, so its name as a city token also covers "Tianjin, Tianjin":
# the city step runs before the region step, and a region entry for it could never be reached.
# 7: restructured into a token -> ISO-3 map and the `usa` positive pack (DESIGN-T183 B2). The
# flat sets are derived from the per-country maps and are unchanged token for token; every open
# posting's `us / non_us / unknown` reading was measured byte-identical across the change.
# 6: NON_US_ISO3_SUFFIX added, a curated inclusion list read as a trailing comma component
# ("Dublin, IRL"), and fji / png added to NON_US_ISO3. 777 open postings whose every segment
# ended in a non-US alpha-3 code read `unknown` and failed open (CAN 220, IRL 130, KOR 87,
# JPN 80 ...), three of them in the apply lane. The code
# beats a US city token, so "San Francisco,CRI" (Costa Rica) and "Kirkland, QC, CAN" now read
# non-US. The US territories stay out of the set, and so stay fail-open.
# 5: hengelo added. An audit of the post-run apply lane found 4 genuinely foreign postings in
# 203, and Hengelo was the ONLY one a token can fix: the other three are Paris and Dublin, both
# excluded BY NAME above and deliberately left costing us those postings. Measured the way this
# file prescribes -- every posting in the store mentioning `hengelo` is Thales, 17 of them, sole
# location string "Hengelo", and there is NO US namesake it would cost. Latent pool behind it:
# 492 open Thales postings currently classifying `unknown`.
# 4: kaunas / zhubei / wuxi / saint-etienne added to NON_US_CITIES and jiangsu to
# NON_US_REGIONS, from the 2026-08-30 queue audit: six apply-lane postings named a plainly
# foreign office and classified `unknown`, which FAILS OPEN into the apply lane. Each one
# passes the curation test at the top of this file -- name the US employer the token would
# cost you, and there is none. `Dublin` came up in the same batch and is STILL excluded,
# for the reason already written above.
# 3: US_STATE_NAME_TO_ABBREV added and the two state sets derived from it. The classifier's
# own tokens are unchanged — the map exists so `core.normalize.canonical_location` can fold
# "Austin, Texas" and "Austin, TX" to one identity component.
# 10 (T253): cochrane (Alberta) added to CAN.
# 9 (T424): every open location string was labelled. Countries with no name here ("Viet Nam",
# "Kuwait", "Maldives"), cities seen bare in three or more open postings, and the US names a
# foreign token used to claim ("New London", "South Jordan").
LOCATION_DATA_VERSION = 10

# The one source of truth for US states: both sets below are DERIVED from it, so adding a
# state is one edit, not three that can disagree. Values are USPS abbreviations, which is
# the form `canonical_location` folds every state name to.
#
# "district of columbia" is carried here as a state because every consumer treats DC as one:
# the classifier reads "Washington, DC" as US, and the canonicalizer has to fold
# "Washington, District of Columbia" onto it.
US_STATE_NAME_TO_ABBREV: dict[str, str] = dict({
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca",
    "colorado": "co", "connecticut": "ct", "delaware": "de", "florida": "fl", "georgia": "ga",
    "hawaii": "hi", "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia",
    "kansas": "ks", "kentucky": "ky", "louisiana": "la", "maine": "me", "maryland": "md",
    "massachusetts": "ma", "michigan": "mi", "minnesota": "mn", "mississippi": "ms",
    "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny",
    "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok",
    "oregon": "or", "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc",
    "south dakota": "sd", "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt",
    "virginia": "va", "washington": "wa", "west virginia": "wv", "wisconsin": "wi",
    "wyoming": "wy", "district of columbia": "dc",
})

US_STATE_ABBREVS = frozenset(US_STATE_NAME_TO_ABBREV.values())

US_STATE_NAMES = frozenset(US_STATE_NAME_TO_ABBREV)

# WHOLE comma-separated segments that name the United States, for `canonical_location`.
# Deliberately NOT merged into US_MARKERS below: that tuple is matched as a SUBSTRING by the
# classifier, where a two-letter "us" would fire inside "Prussia" or "Houston". Segment
# equality makes the short forms safe, so they live here instead.
US_COUNTRY_SEGMENTS = frozenset(
    {
        "united states of america", "united states", "usa", "u.s.a.", "u.s.a", "u.s.", "us",
    }
)

# Multi-word first so the longest match is tried before "u.s." / "usa".
US_MARKERS = tuple((
    "united states of america",
    "united states",
    "u.s.a.",
    "u.s.a",
    "u.s.",
    "usa",
))

US_CITIES = frozenset(
    {
        "san francisco", "south san francisco", "new york", "new york city", "nyc", "seattle",
        "san jose", "chicago", "austin", "boston", "palo alto", "los angeles", "denver",
        "pittsburgh", "tarrytown", "waltham", "mountain view", "sunnyvale", "cupertino",
        "menlo park", "bellevue", "redmond", "atlanta", "dallas", "houston", "san diego",
        "san mateo", "santa clara", "irvine", "plano", "raleigh", "durham", "philadelphia",
        "phoenix", "portland", "san antonio", "nashville", "charlotte", "detroit", "miami",
        "minneapolis", "salt lake city", "kansas city", "san bruno", "foster city",
        "brooklyn", "bethesda", "reston", "mclean", "fremont", "oakland", "berkeley",
        "culver city", "santa monica", "kirkland", "boulder", "ann arbor", "provo",
        "chandler", "tempe", "scottsdale", "cincinnati", "cleveland", "indianapolis", "tampa",
        "orlando", "jacksonville", "sacramento", "el segundo", "pasadena", "alpharetta",
        "addison", "westlake", "chapel hill", "santa barbara", "san ramon", "sandy springs",
        # T424: bare in 8 or more open postings, with no foreign namesake a posting would mean.
        "olathe", "huntington beach", "redwood city", "fort worth", "omaha", "st. louis",
        "las vegas", "lehi", "alameda", "tulsa", "overland park", "cary", "des moines",
        "fayetteville", "scotts valley", "san leandro", "playa vista", "milwaukee", "cedar rapids",
        "long beach", "herndon", "bothell", "parsippany", "little rock", "milpitas",
        "annapolis junction", "emeryville", "white plains", "west palm beach", "fort collins",
        "jersey city", "new haven", "king of prussia", "bozeman", "naperville", "fort lauderdale",
        "missoula", "joplin", "orange county", "state college", "silicon valley", "boca raton",
        "union city", "new orleans", "tucson", "woodinville", "oxnard", "knoxville", "sioux falls",
        "schenectady", "torrance", "pleasanton", "waco", "wichita", "albuquerque", "billerica",
        "boise", "manhattan", "hayward", "san luis obispo", "greensboro", "huntsville", "bay area",
        "sf", "dfw", "nyhq", "needham", "hartford", "albany",
    }
)

# Every foreign token maps to the ISO-3 countries it names. A token naming more than one country
# (a macro-region) maps to all of them, so a tenant targeting one of them reads it as a possible
# home posting. NO token here maps to "USA": a US reading comes only from the `usa` POSITIVE pack
# below, whose strong signals are tried before this map and whose weak ones after it.
COUNTRY_NAMES_BY_ISO3: dict[str, frozenset[str]] = dict(
    ABW=frozenset({"aruba"}),
    AFG=frozenset({"afghanistan"}),
    AGO=frozenset({"angola"}),
    ALB=frozenset({"albania"}),
    AND=frozenset({"andorra"}),
    ARE=frozenset({"uae", "united arab emirates"}),
    ARG=frozenset({"argentina"}),
    ARM=frozenset({"armenia"}),
    ATG=frozenset({"antigua"}),
    AUS=frozenset({"australia"}),
    AUT=frozenset({"austria"}),
    AZE=frozenset({"azerbaijan"}),
    BDI=frozenset({"burundi"}),
    BEL=frozenset({"belgium"}),
    BEN=frozenset({"benin"}),
    BFA=frozenset({"burkina faso"}),
    BGD=frozenset({"bangladesh"}),
    BGR=frozenset({"bulgaria"}),
    BHR=frozenset({"bahrain"}),
    BHS=frozenset({"bahamas"}),
    BIH=frozenset({"bosnia"}),
    BLR=frozenset({"belarus"}),
    BLZ=frozenset({"belize"}),
    BMU=frozenset({"bermuda"}),
    BOL=frozenset({"bolivia"}),
    BRA=frozenset({"brasil", "brazil"}),
    BRB=frozenset({"barbados"}),
    BRN=frozenset({"brunei"}),
    BTN=frozenset({"bhutan"}),
    BWA=frozenset({"botswana"}),
    CAN=frozenset({"canada"}),
    CHE=frozenset({"switzerland"}),
    CHL=frozenset({"chile"}),
    CHN=frozenset({"china"}),
    CIV=frozenset({"cote d'ivoire", "ivory coast"}),
    CMR=frozenset({"cameroon"}),
    COD=frozenset({"democratic republic of the congo", "drc"}),
    COG=frozenset({"republic of the congo"}),
    COL=frozenset({"colombia"}),
    CPV=frozenset({"cabo verde", "cape verde"}),
    CRI=frozenset({"costa rica"}),
    CUB=frozenset({"cuba"}),
    CUW=frozenset({"curacao"}),
    CYM=frozenset({"cayman", "cayman islands", "grand cayman"}),
    CYP=frozenset({"cyprus"}),
    CZE=frozenset({"czech", "czechia"}),
    DEU=frozenset({"germany", "deutschland"}),
    DJI=frozenset({"djibouti"}),
    DNK=frozenset({"denmark"}),
    DOM=frozenset({"dominican republic"}),
    DZA=frozenset({"algeria"}),
    ECU=frozenset({"ecuador"}),
    EGY=frozenset({"egypt"}),
    ERI=frozenset({"eritrea"}),
    ESP=frozenset({"espana", "spain"}),
    EST=frozenset({"estonia"}),
    ETH=frozenset({"ethiopia"}),
    FIN=frozenset({"finland"}),
    FJI=frozenset({"fiji"}),
    FRA=frozenset({"france"}),
    GAB=frozenset({"gabon"}),
    GBR=frozenset({
        "england", "great britain", "scotland", "u.k", "u.k.", "united kingdom", "wales",
    }),
    GHA=frozenset({"ghana"}),
    GIB=frozenset({"gibraltar"}),
    GLP=frozenset({"guadeloupe"}),
    GMB=frozenset({"gambia"}),
    GRC=frozenset({"greece"}),
    GRD=frozenset({"grenada"}),
    GRL=frozenset({"greenland"}),
    GTM=frozenset({"guatemala"}),
    GUY=frozenset({"guyana"}),
    HKG=frozenset({"hong kong"}),
    HND=frozenset({"honduras"}),
    HRV=frozenset({"croatia"}),
    HTI=frozenset({"haiti"}),
    HUN=frozenset({"hungary"}),
    IDN=frozenset({"indonesia"}),
    IMN=frozenset({"isle of man"}),
    IND=frozenset({"india"}),
    IRL=frozenset({"ireland"}),
    IRN=frozenset({"iran"}),
    IRQ=frozenset({"iraq"}),
    ISL=frozenset({"iceland"}),
    ISR=frozenset({"israel"}),
    ITA=frozenset({"italia", "italy"}),
    JAM=frozenset({"jamaica"}),
    JOR=frozenset({"jordan"}),
    JPN=frozenset({"japan"}),
    KAZ=frozenset({"kazakhstan"}),
    KEN=frozenset({"kenya"}),
    KGZ=frozenset({"kyrgyzstan"}),
    KHM=frozenset({"cambodia"}),
    KNA=frozenset({"saint kitts and nevis", "st. kitts"}),
    KOR=frozenset({"south korea", "korea"}),
    KWT=frozenset({"kuwait"}),
    LAO=frozenset({"laos"}),
    LBN=frozenset({"lebanon"}),
    LBY=frozenset({"libya"}),
    LCA=frozenset({"saint lucia", "st. lucia"}),
    LIE=frozenset({"liechtenstein"}),
    LKA=frozenset({"sri lanka"}),
    LSO=frozenset({"lesotho"}),
    LTU=frozenset({"lithuania"}),
    LUX=frozenset({"luxembourg"}),
    LVA=frozenset({"latvia"}),
    MAC=frozenset({"macao", "macau"}),
    MAR=frozenset({"morocco"}),
    MCO=frozenset({"monaco"}),
    MDA=frozenset({"moldova"}),
    MDG=frozenset({"madagascar"}),
    MDV=frozenset({"maldives"}),
    MEX=frozenset({"mexico"}),
    MKD=frozenset({"north macedonia"}),
    MLI=frozenset({"mali"}),
    MLT=frozenset({"malta"}),
    MMR=frozenset({"myanmar"}),
    MNE=frozenset({"montenegro"}),
    MNG=frozenset({"mongolia"}),
    MOZ=frozenset({"mozambique"}),
    MRT=frozenset({"mauritania"}),
    MTQ=frozenset({"martinique"}),
    MUS=frozenset({"mauritius"}),
    MWI=frozenset({"malawi"}),
    MYS=frozenset({"malaysia"}),
    NAM=frozenset({"namibia"}),
    NCL=frozenset({"new caledonia"}),
    NGA=frozenset({"nigeria"}),
    NIC=frozenset({"nicaragua"}),
    NLD=frozenset({"netherlands"}),
    NOR=frozenset({"norway"}),
    NPL=frozenset({"nepal"}),
    NZL=frozenset({"new zealand"}),
    OMN=frozenset({"oman"}),
    PAK=frozenset({"pakistan"}),
    PAN=frozenset({"panama"}),
    PER=frozenset({"peru"}),
    PHL=frozenset({"philippines"}),
    PNG=frozenset({"papua new guinea"}),
    POL=frozenset({"poland"}),
    PRK=frozenset({"north korea"}),
    PRT=frozenset({"portugal"}),
    PRY=frozenset({"paraguay"}),
    PSE=frozenset({"palestine"}),
    PYF=frozenset({"french polynesia", "polynesie francaise"}),
    QAT=frozenset({"qatar"}),
    ROU=frozenset({"romania"}),
    RUS=frozenset({"russia", "russian federation"}),
    RWA=frozenset({"rwanda"}),
    SAU=frozenset({"saudi arabia"}),
    SDN=frozenset({"sudan"}),
    SEN=frozenset({"senegal"}),
    SGP=frozenset({"singapore"}),
    SLE=frozenset({"sierra leone"}),
    SLV=frozenset({"el salvador"}),
    SOM=frozenset({"somalia"}),
    SRB=frozenset({"serbia"}),
    SUR=frozenset({"suriname"}),
    SVK=frozenset({"slovakia"}),
    SVN=frozenset({"slovenia"}),
    SWE=frozenset({"sweden"}),
    SWZ=frozenset({"eswatini"}),
    SXM=frozenset({"sint maarten"}),
    SYC=frozenset({"seychelles"}),
    SYR=frozenset({"syria"}),
    TCA=frozenset({"turks and caicos"}),
    TGO=frozenset({"togo"}),
    THA=frozenset({"thailand"}),
    TJK=frozenset({"tajikistan"}),
    TKM=frozenset({"turkmenistan"}),
    TLS=frozenset({"timor-leste"}),
    TTO=frozenset({"trinidad", "trinidad and tobago"}),
    TUN=frozenset({"tunisia"}),
    TUR=frozenset({"turkey", "turkiye"}),
    TWN=frozenset({"taiwan"}),
    TZA=frozenset({"tanzania"}),
    UGA=frozenset({"uganda"}),
    UKR=frozenset({"ukraine"}),
    URY=frozenset({"uruguay"}),
    UZB=frozenset({"uzbekistan"}),
    VEN=frozenset({"venezuela"}),
    VNM=frozenset({"viet nam", "vietnam"}),
    VUT=frozenset({"vanuatu"}),
    YEM=frozenset({"yemen"}),
    ZAF=frozenset({"south africa"}),
    ZMB=frozenset({"zambia"}),
    ZWE=frozenset({"zimbabwe"}),
)

# UNAMBIGUOUS foreign cities only (see the module docstring's curation rule). Provenance of the
# later additions: kaunas / zhubei / wuxi / saint-etienne came from the 2026-08-30 queue audit,
# each a bare office name with no country suffix to do the work; hengelo is version 5 below; and
# buc / basel / penzberg ... yinchuan were added after run 65, every one having reached a ranked
# shortlist through the `unknown` fail-open, each checked against the corpus for a US namesake
# before being admitted (see the rejected list in the module docstring).
CITIES_BY_ISO3: dict[str, frozenset[str]] = dict(
    ARE=frozenset({"dubai", "abu dhabi"}),
    ARG=frozenset({"buenos aires", "rosario"}),
    AUS=frozenset({"adelaide", "brisbane", "canberra", "melbourne", "perth", "sydney"}),
    AUT=frozenset({"gratkorn", "graz", "klagenfurt", "salzburg", "vienna", "villach"}),
    AZE=frozenset({"baku"}),
    BEL=frozenset({"antwerp", "brussels", "diegem", "leuven"}),
    BGD=frozenset({"dhaka"}),
    BGR=frozenset({"sofia"}),
    BHR=frozenset({"manama"}),
    BIH=frozenset({"sarajevo"}),
    BLR=frozenset({"minsk"}),
    BRA=frozenset({
        "barueri", "belo horizonte", "brasilia", "campinas", "curitiba", "florianopolis",
        "florianópolis", "fortaleza", "goiania", "guarulhos", "joao pessoa", "joinville",
        "londrina", "maceio", "manaus", "recife", "rio de janeiro", "sao jose dos campos",
        "sao paulo", "sorocaba", "são josé dos campos", "são paulo", "varginha",
    }),
    CAN=frozenset({
        "brossard", "calgary", "cochrane", "edmonton", "gatineau", "kelowna", "kitchener",
        "longueuil", "mississauga", "montreal", "ottawa", "quebec city", "saguenay", "saskatoon",
        "toronto", "vancouver", "winnipeg",
    }),
    CHE=frozenset({
        "basel", "furttal", "geneva", "kaiseraugst", "lausanne", "st. gallen", "zurich", "zürich",
    }),
    CHL=frozenset({"santiago"}),
    CHN=frozenset({
        "beijing", "changchun", "changsha", "chengdu", "chongqing", "foshan", "fuzhou",
        "guangzhou", "guiyang", "haikou", "hangzhou", "harbin", "hefei", "hohhot", "jiaxing",
        "jinan", "jining", "kunming", "lanzhou", "lhasa", "nanchang", "nanjing", "nanning",
        "qingdao", "shanghai", "shenyang", "shenzhen", "shijiazhuang", "suzhou", "taiyuan",
        "tianjin", "urumqi", "wuhan", "wuxi", "xian", "xianyang", "xining", "yinchuan",
        "zhengzhou", "zhuzhou",
    }),
    CIV=frozenset({"abidjan"}),
    CMR=frozenset({"douala"}),
    COL=frozenset({"bogota", "bogotá", "medellin", "medellín"}),
    CRI=frozenset({"alajuela", "heredia"}),
    CYP=frozenset({"limassol", "nicosia"}),
    CZE=frozenset({"prague", "brno"}),
    DEU=frozenset({
        "aachen", "aalen", "augsburg", "bayreuth", "berlin", "boblingen", "bochum", "bonn",
        "bremerhaven", "böblingen", "chemnitz", "cologne", "darmstadt", "dortmund", "duesseldorf",
        "dusseldorf", "düsseldorf", "erfurt", "frankfurt", "freiburg", "grenzach", "hamburg",
        "hannover", "heilbronn", "immenstaad", "ingolstadt", "kaiserslautern", "karlsruhe",
        "kassel", "kleinmachnow", "koblenz", "landshut", "leipzig", "magdeburg", "mainz",
        "mannheim", "marburg", "munchen", "munich", "nuremberg", "oberkochen", "passau",
        "penzberg", "regensburg", "reutlingen", "rostock", "stuttgart", "trier", "ulm",
        "wiesbaden", "wurzburg",
    }),
    DNK=frozenset({"aalborg", "aarhus", "copenhagen", "esbjerg", "odense"}),
    DZA=frozenset({"annaba"}),
    ECU=frozenset({"quito"}),
    EGY=frozenset({"cairo"}),
    ESP=frozenset({
        "a coruna", "alicante", "barcelona", "bilbao", "getafe", "girona", "lleida", "madrid",
        "sant cugat del valles", "sant cugat del vallès", "seville", "tarragona", "zaragoza",
    }),
    EST=frozenset({"tallinn"}),
    FIN=frozenset({"espoo", "helsinki", "lappeenranta", "tampere", "vantaa"}),
    FRA=frozenset({
        "annecy", "belfort", "bordeaux", "buc", "clermont-ferrand", "dijon", "grenoble",
        "issy les moulineaux", "issy-les-moulineaux", "lille", "lyon", "marseille", "massy",
        "nantes", "neuilly-sur-seine", "orly", "rennes", "rungis", "saint-etienne",
        "sophia antipolis", "sophia-antipolis", "st etienne", "st. etienne", "strasbourg",
        "suresnes", "toulon", "toulouse", "velizy-villacoublay", "villeurbanne",
    }),
    GBR=frozenset({
        "belfast", "edinburgh", "glasgow", "leeds", "london", "manchester", "solihull",
        "stevenage",
    }),
    GEO=frozenset({"batumi", "tbilisi"}),
    GHA=frozenset({"accra"}),
    GRC=frozenset({"athens", "thessaloniki"}),
    HRV=frozenset({"zagreb"}),
    HUN=frozenset({"budapest"}),
    IDN=frozenset({"batam", "jakarta"}),
    IND=frozenset({
        "ahmedabad", "bangalore", "bengaluru", "chandigarh", "chennai", "coimbatore", "delhi",
        "gurgaon", "gurugram", "hyderabad", "indore", "jaipur", "kochi", "kolkata", "mumbai",
        "nagpur", "new delhi", "noida", "pune", "surat",
    }),
    IRL=frozenset({"cork", "galway"}),
    IRQ=frozenset({"baghdad"}),
    ISL=frozenset({"reykjavik", "reykjavík"}),
    ISR=frozenset({"haifa", "herzliya", "kfar saba", "ramat gan", "rehovot", "tel aviv"}),
    ITA=frozenset({
        "assago", "bologna", "brescia", "milan", "milano", "rome", "torino", "treviso", "trieste",
        "turin",
    }),
    JOR=frozenset({"amman"}),
    JPN=frozenset({
        "fukuoka", "hino", "kawasaki", "kyoto", "nagoya", "osaka", "saitama", "tokyo", "yokohama",
    }),
    KAZ=frozenset({"almaty", "astana"}),
    KEN=frozenset({"nairobi"}),
    KGZ=frozenset({"bishkek"}),
    KHM=frozenset({"phnom penh"}),
    KOR=frozenset({"seoul", "busan", "incheon", "seongnam"}),
    LBN=frozenset({"beirut"}),
    LTU=frozenset({"kaunas", "vilnius"}),
    LVA=frozenset({"riga"}),
    MAR=frozenset({"casablanca", "marrakech", "tangier"}),
    MDA=frozenset({"chisinau"}),
    MEX=frozenset({
        "cdmx", "ciudad juarez", "ciudad juárez", "guadalajara", "huixquilucan de degollado",
        "mexicali", "mexico city", "monterrey", "queretaro", "tijuana",
    }),
    MKD=frozenset({"skopje"}),
    MNG=frozenset({"ulaanbaatar"}),
    MYS=frozenset({"ipoh", "johor bahru", "kuala lumpur", "penang", "petaling jaya", "shah alam"}),
    NGA=frozenset({"lagos"}),
    NLD=frozenset({
        "amersfoort", "amsterdam", "drachten", "eindhoven", "haarlem", "hengelo", "hilversum",
        "nieuwegein", "rijswijk", "rotterdam", "the hague", "utrecht",
    }),
    NOR=frozenset({"bergen", "fornebu", "lindesnes", "oslo", "stavanger"}),
    NPL=frozenset({"kathmandu"}),
    NZL=frozenset({"auckland", "wellington", "christchurch"}),
    OMN=frozenset({"muscat"}),
    PAK=frozenset({"islamabad", "karachi", "lahore"}),
    PER=frozenset({"lima"}),
    PHL=frozenset({"cebu city", "davao", "makati", "manila", "pasig", "quezon city", "taguig"}),
    POL=frozenset({
        "gdansk", "krakow", "kraków", "lodz", "poznan", "warsaw", "warszawa", "wroclaw", "wrocław",
        "łódź",
    }),
    PRT=frozenset({"lisbon", "porto", "carnaxide"}),
    PRY=frozenset({"asuncion"}),
    QAT=frozenset({"doha"}),
    ROU=frozenset({"brasov", "bucharest", "cluj-napoca", "craiova", "iasi", "timisoara"}),
    RUS=frozenset({"vladivostok"}),
    SAU=frozenset({"king abdullah economic city", "riyadh"}),
    SGP=frozenset({"singapore"}),
    SLV=frozenset({"san salvador"}),
    SRB=frozenset({"belgrade", "novi sad"}),
    SVK=frozenset({"bratislava"}),
    SVN=frozenset({"ljubljana"}),
    SWE=frozenset({
        "danderyd", "gothenburg", "helsingborg", "malmo", "stockholm", "uppsala", "vasteras",
    }),
    THA=frozenset({"bangkok", "chiang mai", "chonburi", "phuket"}),
    TUN=frozenset({"tunis"}),
    TUR=frozenset({"istanbul", "ankara"}),
    TWN=frozenset({"zhubei", "taipei", "kaohsiung", "hsinchu", "taoyuan", "taichung"}),
    UGA=frozenset({"kampala"}),
    UKR=frozenset({"kiev", "kyiv", "lviv"}),
    UZB=frozenset({"tashkent"}),
    VNM=frozenset({"bac ninh", "can tho", "da nang", "hai phong", "hanoi", "ho chi minh"}),
    ZAF=frozenset({"cape town", "durban", "johannesburg", "pretoria"}),
)

_EU = frozenset(
    {
        "AUT", "BEL", "BGR", "CYP", "CZE", "DEU", "DNK", "ESP", "EST", "FIN", "FRA", "GRC",
        "HRV", "HUN", "IRL", "ITA", "LTU", "LUX", "LVA", "MLT", "NLD", "POL", "PRT", "ROU",
        "SVK", "SVN", "SWE",
    }
)
_EUROPE = frozenset(
    {
        "ALA", "ALB", "AND", "ARM", "AUT", "AZE", "BEL", "BGR", "BIH", "BLR", "CHE", "CYP",
        "CZE", "DEU", "DNK", "ESP", "EST", "FIN", "FRA", "FRO", "GBR", "GEO", "GGY", "GIB",
        "GRC", "HRV", "HUN", "IMN", "IRL", "ISL", "ITA", "JEY", "LIE", "LTU", "LUX", "LVA",
        "MCO", "MDA", "MKD", "MLT", "MNE", "NLD", "NOR", "POL", "PRT", "ROU", "RUS", "SJM",
        "SMR", "SRB", "SVK", "SVN", "SWE", "TUR", "UKR", "VAT",
    }
)
_MIDDLE_EAST = frozenset(
    {
        "ARE", "BHR", "CYP", "EGY", "IRN", "IRQ", "ISR", "JOR", "KWT", "LBN", "OMN", "PSE",
        "QAT", "SAU", "SYR", "TUR", "YEM",
    }
)
_AFRICA = frozenset(
    {
        "AGO", "BDI", "BEN", "BFA", "BWA", "CAF", "CIV", "CMR", "COD", "COG", "COM", "CPV",
        "DJI", "DZA", "EGY", "ERI", "ESH", "ETH", "GAB", "GHA", "GIN", "GMB", "GNB", "GNQ",
        "KEN", "LBR", "LBY", "LSO", "MAR", "MDG", "MLI", "MOZ", "MRT", "MUS", "MWI", "MYT",
        "NAM", "NER", "NGA", "REU", "RWA", "SDN", "SEN", "SHN", "SLE", "SOM", "SSD", "STP",
        "SWZ", "SYC", "TCD", "TGO", "TUN", "TZA", "UGA", "ZAF", "ZMB", "ZWE",
    }
)
_ASIA = frozenset(
    {
        "AFG", "ARE", "ARM", "AZE", "BGD", "BHR", "BRN", "BTN", "CHN", "CYP", "GEO", "HKG",
        "IDN", "IND", "IRN", "IRQ", "ISR", "JOR", "JPN", "KAZ", "KGZ", "KHM", "KOR", "KWT",
        "LAO", "LBN", "LKA", "MAC", "MDV", "MMR", "MNG", "MYS", "NPL", "OMN", "PAK", "PHL",
        "PRK", "PSE", "QAT", "SAU", "SGP", "SYR", "THA", "TJK", "TKM", "TLS", "TUR", "TWN",
        "UZB", "VNM", "YEM",
    }
)
_OCEANIA = frozenset(
    {
        "AUS", "COK", "FJI", "FSM", "KIR", "MHL", "NCL", "NFK", "NIU", "NRU", "NZL", "PLW",
        "PNG", "PYF", "SLB", "TKL", "TON", "TUV", "VUT", "WLF", "WSM",
    }
)
_LATAM = frozenset(
    {
        "ARG", "BHS", "BLZ", "BOL", "BRA", "BRB", "CHL", "COL", "CRI", "CUB", "DOM", "ECU",
        "GTM", "GUF", "GUY", "HND", "HTI", "JAM", "MEX", "NIC", "PAN", "PER", "PRY", "SLV",
        "SUR", "TTO", "URY", "VEN",
    }
)

# Foreign macro-regions and subnational regions. Transcontinental countries sit in every region
# they touch: a region test only ever widens what a target can KEEP. The subnational names
# ("Saxony", "Thuringia") arrive as a whole location string where a provider names the state
# instead of the city; Chinese provinces arrive as the second segment of a "City, Province"
# location with no country ever named ("Wuxi, Jiangsu"), exactly as the German states do.
REGIONS_TO_ISO3: dict[str, frozenset[str]] = dict({
    "emea": _EUROPE | _MIDDLE_EAST | _AFRICA,
    "apac": _ASIA | _OCEANIA,
    "latam": _LATAM,
    "europe": _EUROPE,
    "uk": frozenset({"GBR"}),
    "eu": _EU,
    "asia": _ASIA,
    "anz": frozenset({"AUS", "NZL"}),
    "middle east": _MIDDLE_EAST,
    "africa": _AFRICA,
    "saxony": frozenset({"DEU"}),
    "thuringia": frozenset({"DEU"}),
    "jiangsu": frozenset({"CHN"}),
    "baja california": frozenset({"MEX"}),
})

# The flat token sets, DERIVED so the per-country maps above stay the one source of truth.
NON_US_COUNTRIES = frozenset().union(*COUNTRY_NAMES_BY_ISO3.values())
NON_US_CITIES = frozenset().union(*CITIES_BY_ISO3.values())
NON_US_REGIONS = frozenset(REGIONS_TO_ISO3)

# ISO 3166-1 alpha-3 country codes, for providers that emit a country code where no city token
# exists: a site code ("VNM06-01-Ho Chi Minh"), a dash prefix ("BGR-Varna"), or a parenthesised
# suffix ("Remote (IND)"). Only the ALPHA-3 form is read: a 2-letter code collides with 51 US
# state abbreviations ("IN" is Indiana as often as India, "DE" Delaware as often as Germany)
# and with department and compass prefixes ("IT -", "SE -"). "usa" is deliberately absent.
# So are the US territories "pri", "gum", "vir", "asm", "mnp" and "umi": they stay `unknown`,
# fail-open, because whether a territory counts as the US is a policy question, not this table's.
NON_US_ISO3 = frozenset(
    {
        "afg", "alb", "and", "are", "arg", "arm", "aus", "aut", "aze", "bel", "bgd", "bgr",
        "bih", "blr", "bra", "can", "che", "chl", "chn", "civ", "cmr", "cod", "col", "cri",
        "cyp", "cze", "deu", "dnk", "dom", "ecu", "egy", "esp", "est", "eth", "fin", "fra",
        "gbr", "geo", "gha", "grc", "gtm", "hkg", "hnd", "hrv", "hun", "idn", "ind", "irl",
        "isl", "isr", "ita", "jor", "jpn", "kaz", "ken", "khm", "kor", "kwt", "lbn", "lka",
        "ltu", "lux", "lva", "mar", "mda", "mex", "mkd", "mlt", "mmr", "mus", "mys", "nga",
        "nld", "nor", "npl", "nzl", "pak", "pan", "per", "phl", "pol", "prt", "pry", "qat",
        "rou", "rus", "rwa", "sau", "sgp", "slv", "srb", "svk", "svn", "swe", "tha", "tun",
        "tur", "twn", "tza", "uga", "ukr", "ury", "uzb", "ven", "vnm", "zaf",
        # Fiji and Papua New Guinea: seen as a trailing ", FJI" / ", PNG" in the open pool.
        "fji", "png",
    }
)

# Two-letter country prefixes a provider writes before a site ("MX-BCN-MEXICALI", "AU - NSW"). Only
# codes that are no US state and no department or compass prefix ("IT -", "SE -", "HR -", "QA -").
COUNTRY_PREFIXES: dict[str, str] = dict(
    AT="AUT", AU="AUS", BE="BEL", BR="BRA", CH="CHE", CN="CHN", CR="CRI", CZ="CZE", DK="DNK",
    ES="ESP", FI="FIN", FR="FRA", GB="GBR", HK="HKG", HU="HUN", IE="IRL", JP="JPN", KR="KOR",
    MX="MEX", MY="MYS", NL="NLD", NZ="NZL", PH="PHL", PL="POL", PT="PRT", RO="ROU", SG="SGP",
    TH="THA", TR="TUR", TW="TWN", UK="GBR", VN="VNM",
)

# A foreign region's code that is also a US state's, where the city settles it and no US town of
# that name is in that state: Tamil Nadu, Western Australia, Noord-Holland.
FOREIGN_CITY_CODES: dict[tuple[str, str], str] = dict({
    ("chennai", "TN"): "IND", ("coimbatore", "TN"): "IND", ("perth", "WA"): "AUS",
    ("amsterdam", "NH"): "NLD", ("hilversum", "NH"): "NLD",
})

# ISO 3166-1 alpha-3, every officially assigned code (249), UPPERCASE as the standard writes it.
# The closed vocabulary of a profile's `target_countries`: a code outside it is a typed failure at
# the write boundary, never a new bucket. Alpha-3 only, for the reason `NON_US_ISO3` gives.
ISO3166_ALPHA3 = frozenset(
    {
        "ABW", "AFG", "AGO", "AIA", "ALA", "ALB", "AND", "ARE", "ARG", "ARM", "ASM", "ATA",
        "ATF", "ATG", "AUS", "AUT", "AZE", "BDI", "BEL", "BEN", "BES", "BFA", "BGD", "BGR",
        "BHR", "BHS", "BIH", "BLM", "BLR", "BLZ", "BMU", "BOL", "BRA", "BRB", "BRN", "BTN",
        "BVT", "BWA", "CAF", "CAN", "CCK", "CHE", "CHL", "CHN", "CIV", "CMR", "COD", "COG",
        "COK", "COL", "COM", "CPV", "CRI", "CUB", "CUW", "CXR", "CYM", "CYP", "CZE", "DEU",
        "DJI", "DMA", "DNK", "DOM", "DZA", "ECU", "EGY", "ERI", "ESH", "ESP", "EST", "ETH",
        "FIN", "FJI", "FLK", "FRA", "FRO", "FSM", "GAB", "GBR", "GEO", "GGY", "GHA", "GIB",
        "GIN", "GLP", "GMB", "GNB", "GNQ", "GRC", "GRD", "GRL", "GTM", "GUF", "GUM", "GUY",
        "HKG", "HMD", "HND", "HRV", "HTI", "HUN", "IDN", "IMN", "IND", "IOT", "IRL", "IRN",
        "IRQ", "ISL", "ISR", "ITA", "JAM", "JEY", "JOR", "JPN", "KAZ", "KEN", "KGZ", "KHM",
        "KIR", "KNA", "KOR", "KWT", "LAO", "LBN", "LBR", "LBY", "LCA", "LIE", "LKA", "LSO",
        "LTU", "LUX", "LVA", "MAC", "MAF", "MAR", "MCO", "MDA", "MDG", "MDV", "MEX", "MHL",
        "MKD", "MLI", "MLT", "MMR", "MNE", "MNG", "MNP", "MOZ", "MRT", "MSR", "MTQ", "MUS",
        "MWI", "MYS", "MYT", "NAM", "NCL", "NER", "NFK", "NGA", "NIC", "NIU", "NLD", "NOR",
        "NPL", "NRU", "NZL", "OMN", "PAK", "PAN", "PCN", "PER", "PHL", "PLW", "PNG", "POL",
        "PRI", "PRK", "PRT", "PRY", "PSE", "PYF", "QAT", "REU", "ROU", "RUS", "RWA", "SAU",
        "SDN", "SEN", "SGP", "SGS", "SHN", "SJM", "SLB", "SLE", "SLV", "SMR", "SOM", "SPM",
        "SRB", "SSD", "STP", "SUR", "SVK", "SVN", "SWE", "SWZ", "SXM", "SYC", "SYR", "TCA",
        "TCD", "TGO", "THA", "TJK", "TKL", "TKM", "TLS", "TON", "TTO", "TUN", "TUR", "TUV",
        "TWN", "TZA", "UGA", "UKR", "UMI", "URY", "USA", "UZB", "VAT", "VCT", "VEN", "VGB",
        "VIR", "VNM", "VUT", "WLF", "WSM", "YEM", "ZAF", "ZMB", "ZWE",
    }
)

# ISO 3166-1 alpha-3 -> alpha-2, for every code in `ISO3166_ALPHA3` (the two are pinned equal by
# test). Universal data, not a preference: it is how a search host that takes a two-letter
# country (Indeed's `co=`) is addressed from a profile's alpha-3 `target_countries`.
ISO3166_ALPHA2 = dict(
        ABW="AW", AFG="AF", AGO="AO", AIA="AI", ALA="AX", ALB="AL", AND="AD", ARE="AE", ARG="AR",
        ARM="AM", ASM="AS", ATA="AQ", ATF="TF", ATG="AG", AUS="AU", AUT="AT", AZE="AZ", BDI="BI",
        BEL="BE", BEN="BJ", BES="BQ", BFA="BF", BGD="BD", BGR="BG", BHR="BH", BHS="BS", BIH="BA",
        BLM="BL", BLR="BY", BLZ="BZ", BMU="BM", BOL="BO", BRA="BR", BRB="BB", BRN="BN", BTN="BT",
        BVT="BV", BWA="BW", CAF="CF", CAN="CA", CCK="CC", CHE="CH", CHL="CL", CHN="CN", CIV="CI",
        CMR="CM", COD="CD", COG="CG", COK="CK", COL="CO", COM="KM", CPV="CV", CRI="CR", CUB="CU",
        CUW="CW", CXR="CX", CYM="KY", CYP="CY", CZE="CZ", DEU="DE", DJI="DJ", DMA="DM", DNK="DK",
        DOM="DO", DZA="DZ", ECU="EC", EGY="EG", ERI="ER", ESH="EH", ESP="ES", EST="EE", ETH="ET",
        FIN="FI", FJI="FJ", FLK="FK", FRA="FR", FRO="FO", FSM="FM", GAB="GA", GBR="GB", GEO="GE",
        GGY="GG", GHA="GH", GIB="GI", GIN="GN", GLP="GP", GMB="GM", GNB="GW", GNQ="GQ", GRC="GR",
        GRD="GD", GRL="GL", GTM="GT", GUF="GF", GUM="GU", GUY="GY", HKG="HK", HMD="HM", HND="HN",
        HRV="HR", HTI="HT", HUN="HU", IDN="ID", IMN="IM", IND="IN", IOT="IO", IRL="IE", IRN="IR",
        IRQ="IQ", ISL="IS", ISR="IL", ITA="IT", JAM="JM", JEY="JE", JOR="JO", JPN="JP", KAZ="KZ",
        KEN="KE", KGZ="KG", KHM="KH", KIR="KI", KNA="KN", KOR="KR", KWT="KW", LAO="LA", LBN="LB",
        LBR="LR", LBY="LY", LCA="LC", LIE="LI", LKA="LK", LSO="LS", LTU="LT", LUX="LU", LVA="LV",
        MAC="MO", MAF="MF", MAR="MA", MCO="MC", MDA="MD", MDG="MG", MDV="MV", MEX="MX", MHL="MH",
        MKD="MK", MLI="ML", MLT="MT", MMR="MM", MNE="ME", MNG="MN", MNP="MP", MOZ="MZ", MRT="MR",
        MSR="MS", MTQ="MQ", MUS="MU", MWI="MW", MYS="MY", MYT="YT", NAM="NA", NCL="NC", NER="NE",
        NFK="NF", NGA="NG", NIC="NI", NIU="NU", NLD="NL", NOR="NO", NPL="NP", NRU="NR", NZL="NZ",
        OMN="OM", PAK="PK", PAN="PA", PCN="PN", PER="PE", PHL="PH", PLW="PW", PNG="PG", POL="PL",
        PRI="PR", PRK="KP", PRT="PT", PRY="PY", PSE="PS", PYF="PF", QAT="QA", REU="RE", ROU="RO",
        RUS="RU", RWA="RW", SAU="SA", SDN="SD", SEN="SN", SGP="SG", SGS="GS", SHN="SH", SJM="SJ",
        SLB="SB", SLE="SL", SLV="SV", SMR="SM", SOM="SO", SPM="PM", SRB="RS", SSD="SS", STP="ST",
        SUR="SR", SVK="SK", SVN="SI", SWE="SE", SWZ="SZ", SXM="SX", SYC="SC", SYR="SY", TCA="TC",
        TCD="TD", TGO="TG", THA="TH", TJK="TJ", TKL="TK", TKM="TM", TLS="TL", TON="TO", TTO="TT",
        TUN="TN", TUR="TR", TUV="TV", TWN="TW", TZA="TZ", UGA="UG", UKR="UA", UMI="UM", URY="UY",
        USA="US", UZB="UZ", VAT="VA", VCT="VC", VEN="VE", VGB="VG", VIR="VI", VNM="VN", VUT="VU",
        WLF="WF", WSM="WS", YEM="YE", ZAF="ZA", ZMB="ZM", ZWE="ZW",
)

# The codes read as a trailing comma component ("Dublin, IRL"), matched UPPERCASE as written so
# "Remote, Can" never reads as Canada. It is a WEAKER shape than a site-code prefix or a
# parenthesised suffix, because a US location can end in an uppercase three-letter token that is
# not a country: an airport or site code, or a time zone ("Austin, AUS", "Remote, EST"). And an
# exclusion list cannot close, since some FAA location identifier exists for almost every
# three-letter string. So this is an INCLUSION list, the D-294 pattern: only codes OBSERVED as the
# trailing suffix of a foreign location in the open pool (2026-09-22: CAN 220, IRL 130, KOR 87,
# JPN 80, DEU 43, TWN 38, ITA 27, CHN 23, MYS 20, FRA 18, GBR 10, ROU 9, ... and CRI, KWT), each
# passing the curation test at the top of this file. PHL, IND and AUS were observed too and are
# left out BY NAME: they are the airport codes of Philadelphia, Indianapolis and Austin, which
# employers use as site codes, so 10 open postings ending in them stay `unknown`, as they were.
# Audited the same day over ALL 3,713 stored segments, open and closed, that end in one of these
# codes: every place before the code is foreign (Shanghai, Hiroshima, London, Toronto, ...). A town
# that merely HAS an FAA identifier among them (Challis CHL, Tullahoma THA) is the gazetteer
# namesake the curation rule excludes: no posting writes a US place as "Town, <airport id>".
# Every member must also be in `NON_US_ISO3`.
NON_US_ISO3_SUFFIX = frozenset(
    {
        "aut", "bel", "bra", "can", "chl", "chn", "cri", "deu", "esp", "fin", "fji", "fra",
        "gbr", "idn", "irl", "isr", "ita", "jpn", "kor", "kwt", "mex", "mys", "nld", "per",
        "png", "pol", "rou", "tha", "twn", "vnm",
    }
)

# Multi-region tokens that INCLUDE the US: genuinely undecidable for a strict gate, so unknown.
AMBIGUOUS_REGIONS = frozenset(
    {"americas", "north america", "worldwide", "anywhere", "global", "asia pacific", "remote"}
)

# Geography-free segments — a work arrangement, a placeholder, or an office nickname stub. They
# never decide us/non_us; they are skipped so a real geographic segment beside them still counts.
POLICY_ONLY = frozenset(
    {
        "remote", "hybrid", "on-site", "onsite", "on site", "in-office", "in office",
        "n/a", "na", "flexible", "distributed", "headquarters", "hq", "multiple locations",
        "various", "other", "unspecified", "tbd", "",
    }
)


@dataclass(frozen=True)
class CountryPack:
    """One country's POSITIVE signals, so the resolver can confirm that country, not guess it.

    ``strong`` signals are read BEFORE the foreign token map: an explicit country marker, a
    bare country token, a subdivision name, or a TWO-letter subdivision code as a "City, XX"
    suffix, uppercase as written. That order is what keeps "Vienna, VA" and "London, ON" in
    their pack's country. ``weak`` signals (a postal code, a city) are read AFTER it, so a
    foreign city sharing a pack city's name ("Manchester, UK") still reads as foreign.
    """

    iso3: str
    markers: frozenset[str]
    bare_tokens: frozenset[str]
    subdivision_names: frozenset[str]
    subdivision_codes: frozenset[str]
    postal_pattern: str | None
    cities: frozenset[str]


USA_PACK = CountryPack(
    iso3="USA",
    markers=frozenset(US_MARKERS),
    # A bare "US"/"U.S." is an explicit US signal and must win within a segment that also names
    # a foreign place ("US, Canada"). Word-bounded, so it never fires inside "Houston".
    # The place names after it hold a foreign token ("New London", "Panama City Beach").
    bare_tokens=frozenset({
        "us", "u.s.", "u.s", "new london", "new england", "south jordan", "west jordan",
        "panama city beach", "south lyon", "new berlin", "new ulm", "jamaica plain",
        "jamaica, queens", "bermuda dunes", "new palestine", "cuba city",
    }),
    subdivision_names=US_STATE_NAMES,
    subdivision_codes=US_STATE_ABBREVS,
    # Read after the token map, so a foreign postal code beside its country
    # ("Berlin, Germany 10115") stays foreign.
    postal_pattern=r"(?<!\d)\d{5}(?:-\d{4})?(?!\d)",
    cities=US_CITIES,
)

# The packs that ship. Any other country's pack comes from the tenant's config (DESIGN-T183 Q6).
BUNDLED_PACKS = tuple((USA_PACK,))


# Eligibility needs the actual jurisdiction even for a tenant who has no location
# target. A Canadian province disambiguates a city such as London, ON. This does
# not arm a ranking target or change the precedence of the US pack.
AUTHORIZATION_PACKS = (*BUNDLED_PACKS, CountryPack(
    iso3="CAN",
    markers=COUNTRY_NAMES_BY_ISO3["CAN"],
    bare_tokens=frozenset(),
    subdivision_names=frozenset(),
    subdivision_codes=frozenset({
        "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT",
    }),
    postal_pattern=None,
    cities=frozenset(),
))
