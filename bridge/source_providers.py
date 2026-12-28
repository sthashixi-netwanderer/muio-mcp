"""Offline catalog, request construction and parsers. No network or desktop access."""
import csv
import io
import json
import math
import re
from urllib.parse import urlsplit


WORLD_BANK = {
    'electricity_kwh_per_capita': ('EG.USE.ELEC.KH.PC', 'kWh/person'),
    'electricity_access': ('EG.ELC.ACCS.ZS', '%'),
    'renewable_electricity_share': ('EG.ELC.RNEW.ZS', '%'),
    'renewable_energy_share': ('EG.FEC.RNEW.ZS', '%'),
    'population': ('SP.POP.TOTL', 'persons'),
    'gdp_current_usd': ('NY.GDP.MKTP.CD', 'USD'),
}
OWID = {
    'electricity_generation': ('generation:total', 'TWh'),
    'electricity_demand': ('demand:total', 'TWh'),
    'solar_generation': ('generation:solar', 'TWh'),
    'wind_generation': ('generation:wind', 'TWh'),
}
IMF = {
    'imf_real_gdp_growth': ('NGDP_RPCH', '%'),
    'imf_gdp_current_usd': ('NGDPD', 'billion USD'),
}
EUROSTAT = {
    'eurostat_renewable_energy_share': ('REN', '%'),
    'eurostat_renewable_electricity_share': ('REN_ELC', '%'),
    'eurostat_renewable_transport_share': ('REN_TRA', '%'),
}
# ISO 3166-1 alpha-3, kept local so discovery never needs a country lookup.
# Three uppercase letters alone would allow aggregate selectors such as ALL.
ISO3 = frozenset('''
ABW AFG AGO AIA ALA ALB AND ARE ARG ARM ASM ATA ATF ATG AUS AUT AZE
BDI BEL BEN BES BFA BGD BGR BHR BHS BIH BLM BLR BLZ BMU BOL BRA BRB BRN BTN BVT BWA
CAF CAN CCK CHE CHL CHN CIV CMR COD COG COK COL COM CPV CRI CUB CUW CXR CYM CYP CZE
DEU DJI DMA DNK DOM DZA ECU EGY ERI ESH ESP EST ETH FIN FJI FLK FRA FRO FSM
GAB GBR GEO GGY GHA GIB GIN GLP GMB GNB GNQ GRC GRD GRL GTM GUF GUM GUY
HKG HMD HND HRV HTI HUN IDN IMN IND IOT IRL IRN IRQ ISL ISR ITA JAM JEY JOR JPN
KAZ KEN KGZ KHM KIR KNA KOR KWT LAO LBN LBR LBY LCA LIE LKA LSO LTU LUX LVA
MAC MAF MAR MCO MDA MDG MDV MEX MHL MKD MLI MLT MMR MNE MNG MNP MOZ MRT MSR MTQ MUS MWI MYS MYT
NAM NCL NER NFK NGA NIC NIU NLD NOR NPL NRU NZL OMN PAK PAN PCN PER PHL PLW PNG POL PRI PRK PRT PRY PSE PYF
QAT REU ROU RUS RWA SAU SDN SEN SGP SGS SHN SJM SLB SLE SLV SMR SOM SPM SRB SSD STP SUR SVK SVN SWE SWZ SXM SYC SYR
TCA TCD TGO THA TJK TKL TKM TLS TON TTO TUN TUR TUV TWN TZA UGA UKR UMI URY USA UZB
VAT VCT VEN VGB VIR VNM VUT WLF WSM YEM ZAF ZMB ZWE
'''.split())

# ISO3 input -> Eurostat geo. Greece uses EL, not ISO alpha-2 GR.
EU_GEO = dict(zip(
    'AUT BEL BGR HRV CYP CZE DNK EST FIN FRA DEU GRC HUN IRL ITA LVA LTU LUX MLT NLD POL PRT ROU SVK SVN ESP SWE ISL NOR'.split(),
    'AT BE BG HR CY CZ DK EE FI FR DE EL HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE IS NO'.split(), strict=True))

CATALOG = {'api.worldbank.org': WORLD_BANK, 'ourworldindata.org': OWID,
           'www.imf.org': IMF, 'ec.europa.eu': EUROSTAT}
PUBLISHERS = {
    'api.worldbank.org': ('World Bank – World Development Indicators',
                          'https://datahelpdesk.worldbank.org/knowledgebase/articles/898581-api-basic-call-structures'),
    'ourworldindata.org': ('Our World in Data – Grapher', 'https://ourworldindata.org/how-to-use-our-world-in-data'),
    'www.imf.org': ('IMF – World Economic Outlook (DataMapper)', 'https://www.imf.org/external/datamapper/api/help'),
    'ec.europa.eu': ('Eurostat – Renewable energy share (nrg_ind_ren)',
                     'https://ec.europa.eu/eurostat/databrowser/product/page/nrg_ind_ren'),
}


def catalog_entries():
    for host, entries in CATALOG.items():
        publisher, documentation = PUBLISHERS[host]
        for series, (code, unit) in entries.items():
            yield dict(series=series, indicator=code, unit=unit, publisher=publisher, host=host,
                       documentation=documentation, frequency='annual',
                       coverage='EU-27, Iceland and Norway' if series in EUROSTAT else 'Varies by country and year')


def plan(series, country, start, end):
    if (country not in ISO3 or type(start) is not int or type(end) is not int
            or not 1900 <= start <= end <= 2100):
        raise ValueError('Use an uppercase ISO3 country and an ordered date range within 1900–2100')
    entry = next((item for item in catalog_entries() if item['series'] == series), None)
    if not entry:
        raise ValueError('Unknown series. Use search_data_sources first')
    code = entry['indicator']
    if series in WORLD_BANK:
        url = (f'https://api.worldbank.org/v2/country/{country}/indicator/{code}'
               f'?date={start}:{end}&format=json&per_page=250&source=2')
    elif series in OWID:
        metric, source = code.split(':')
        url = ('https://ourworldindata.org/grapher/electricity-mix.csv?frequency=annual'
               f'&metric={metric}&source={source}&country={country}&time={start}..{end}')
    elif series in IMF:
        periods = ','.join(map(str, range(start, end + 1)))
        url = f'https://www.imf.org/external/datamapper/api/v2/{code}/{country}?periods={periods}'
    else:
        if country not in EU_GEO:
            raise ValueError('Eurostat coverage: EU-27, Iceland and Norway only')
        url = ('https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/nrg_ind_ren'
               f'?format=JSON&lang=EN&freq=A&unit=PC&nrg_bal={code}&geo={EU_GEO[country]}'
               f'&sinceTimePeriod={start}&untilTimePeriod={end}')
    return dict(entry, country=country, start=start, end=end, url=url,
                citation=f"{entry['publisher']}, {code}, {country}, {start}–{end}")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate key in source JSON')
        result[key] = value
    return result


def decode_response(url, body):
    if urlsplit(url).hostname == 'ourworldindata.org':
        return body.decode('utf-8-sig')
    return json.loads(body, object_pairs_hook=_unique_object)


def _vector(data, length):
    """JSON-stat permits dense arrays or sparse objects keyed by flat index."""
    if isinstance(data, list) and len(data) == length:
        return data
    if isinstance(data, dict) and data.keys() <= {str(i) for i in range(length)}:
        return [data.get(str(i)) for i in range(length)]
    raise ValueError('Invalid Eurostat observation vector')


def _eurostat(request, raw):
    # Only time may vary, so the time index is also the flat observation index.
    expected = {'geo': EU_GEO[request['country']], 'nrg_bal': request['indicator'], 'freq': 'A', 'unit': 'PC'}
    dims = raw['id']
    if (raw['class'] != 'dataset' or raw['version'] != '2.0'
            or raw.get('extension', {}).get('id', 'nrg_ind_ren').lower() != 'nrg_ind_ren'
            or set(dims) != set(expected) | {'time'} or len(dims) != 5 or len(raw['size']) != len(dims)):
        raise ValueError('Unexpected Eurostat dataset or dimensions')
    for dim, size in zip(dims, raw['size']):
        index = raw['dimension'][dim]['category']['index']
        if (type(size) is not int or size != len(index) or any(type(i) is not int for i in index.values())
                or set(index.values()) != set(range(size)) or (dim in expected and index != {expected[dim]: 0})):
            raise ValueError('Unexpected Eurostat dimension index')
    years = raw['dimension']['time']['category']['index']
    values = _vector(raw['value'], len(years))
    flags = _vector(raw.get('status', {}), len(years))
    for year, i in years.items():
        yield year, values[i], flags[i]


def _rows(request, raw):
    country, code = request['country'], request['indicator']
    if request['series'] in EUROSTAT:
        yield from _eurostat(request, raw)
    elif request['series'] in IMF:
        for year, value in raw['values'][code][country].items():
            yield year, value, None
    elif request['series'] in WORLD_BANK:
        meta, rows = raw
        if meta['pages'] not in (1, '1'):
            raise ValueError('Incomplete source response')
        for row in rows or []:
            if row['countryiso3code'] != country or row['indicator']['id'] != code:
                raise ValueError('Unexpected country or indicator in source')
            yield row['date'], row['value'], row.get('obs_status')
    else:
        rows = csv.reader(io.StringIO(raw), strict=True)
        header = next(rows, [])
        if header[:3] != ['Entity', 'Code', 'Year'] or len(header) != 4 or not header[3]:
            raise ValueError('Unexpected Grapher dataset schema')
        for _, iso, year, value in rows:
            if iso == country:
                yield year, float(value) if value else None, None


def parse_dataset(request, raw):
    """Normalize annual points without filling gaps or treating zero as missing."""
    values, flags, seen = {}, {}, set()
    try:
        for year, value, flag in _rows(request, raw):
            if not re.fullmatch('[0-9]{4}', year):
                raise ValueError('Expected annual four-digit source years')
            if not request['start'] <= int(year) <= request['end']:
                continue
            if year in seen:
                raise ValueError('Duplicate source year')
            seen.add(year)
            if flag is not None and flag != '':
                if not isinstance(flag, str) or len(flag) > 32:
                    raise ValueError('Invalid observation flag')
                flags[year] = flag
            if value is not None:
                if type(value) not in (float, int) or not math.isfinite(value):
                    raise ValueError('Invalid observation')
                values[year] = value
        updated = None
        if request['series'] in WORLD_BANK:
            updated = raw[0].get('lastupdated')
        elif request['series'] in EUROSTAT:
            updated = raw.get('updated')
        if updated is not None and (not isinstance(updated, str) or len(updated) > 64):
            raise ValueError('Invalid source update timestamp')
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError, csv.Error) as error:
        raise ValueError('Unexpected source response for the requested country and indicator') from error
    if not values:
        raise ValueError('No observations available for that country and period')
    uncertainty = 'No uncertainty interval supplied'
    if request['series'] in IMF:
        uncertainty += '; World Economic Outlook data may include estimates and projections'
    return dict(request, observations=dict(sorted(values.items())), observation_status=flags,
                publication_updated=updated, uncertainty=uncertainty)
