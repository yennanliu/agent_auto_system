"""Countries and cities a location or a question names. Pure.
"""
import re

# Countries a work-authorization question may name. Keys are canonical names;
# values match the label (lower-cased) or an authorized_countries entry.
_COUNTRIES = {
    # Bare "us" only after "the"/"in": "eligible to work for us?" is not the US.
    "united states": r"united states|\bu\.s\.(a\.)?|\busa\b|\b(the|in) us\b|america",
    "united kingdom": r"united kingdom|\buk\b|britain|england",
    "canada": r"canada", "ireland": r"ireland", "germany": r"germany",
    "netherlands": r"netherlands", "france": r"france", "spain": r"spain|espa[nñ]a",
    "poland": r"poland", "israel": r"israel", "india": r"india",
    "japan": r"japan", "singapore": r"singapore", "australia": r"australia",
    "taiwan": r"taiwan", "hong kong": r"hong kong", "brazil": r"brazil",
    "mexico": r"mexico", "south korea": r"korea", "thailand": r"thailand",
    "slovenia": r"slovenia", "switzerland": r"switzerland", "sweden": r"sweden",
    # Seek / JobStreet markets.
    "new zealand": r"new zealand|aotearoa", "malaysia": r"malaysia",
    "philippines": r"philippines", "indonesia": r"indonesia",
}


# Job locations often give only a city ("Toronto", "San Francisco, CA").
_CITIES = {
    "united states": r"san francisco|new york|seattle|los angeles|mountain view|palo alto|"
                     r"menlo park|sunnyvale|san jose|san mateo|redwood city|bay area|chicago|"
                     r"boston|cambridge, ma|denver|washington,? d\.?c|atlanta|miami|"
                     r"austin|dallas|houston",
    "canada": r"toronto|vancouver|montreal", "ireland": r"dublin",
    "united kingdom": r"london|manchester|edinburgh", "thailand": r"bangkok",
    "new zealand": r"auckland|wellington|christchurch", "malaysia": r"kuala lumpur",
    "philippines": r"manila|makati|cebu", "indonesia": r"jakarta",
    "india": r"gurugram|gurgaon|bengaluru|bangalore|hyderabad|pune|mumbai",
    "slovenia": r"ljubljana", "japan": r"tokyo|osaka",
    "australia": r"sydney|melbourne|brisbane|perth|adelaide|canberra",
    "germany": r"berlin|munich", "netherlands": r"amsterdam", "france": r"paris",
    "israel": r"tel aviv", "brazil": r"s[aã]o paulo", "taiwan": r"taipei|hsinchu|taichung",
    "south korea": r"seoul", "spain": r"madrid|barcelona|valencia|m[aá]laga|bilbao|sevill[ae]", "poland": r"warsaw|krak[oó]w",
}


_US_STATE = re.compile(r",\s*(A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|"
                       r"O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\b")


# Regions where a remote role can be done from anywhere inside them.
_ANYWHERE = re.compile(r"worldwide|anywhere|global|apac|asia", re.I)


def countries_in(text: str) -> set[str]:
    t = (text or "").lower()
    return {name for name, pat in _COUNTRIES.items() if re.search(pat, t)}


def job_countries(location: str) -> set[str] | None:
    """Countries a job's location names (cities and US state codes included).
    ``{"*"}`` for worldwide / APAC remote; ``set()`` when unknown."""
    if _ANYWHERE.search(location or ""):
        return {"*"}
    found = countries_in(location)
    t = (location or "").lower()
    found |= {name for name, pat in _CITIES.items() if re.search(pat, t)}
    if _US_STATE.search(location or ""):
        found.add("united states")
    return found
