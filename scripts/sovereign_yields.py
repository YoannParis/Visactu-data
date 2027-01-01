"""Collect 10-year sovereign yields with explicit source provenance."""
import csv
import io
import json
import math
import re
import http.client
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'sovereign-yields/10y.json'
SOURCES = {
    'IT': dict(source='MTS/Euronext (depuis le 06/10/2026) ; historique : Countryeconomy (jusqu’au 30/09/2026), Investing.com (01–05/10/2026)',
        frequency='quotidienne', series='IT10Y.D.MTS_WITH_DOCUMENTED_HISTORY_V1',
        url='https://www.mtsmarkets.com/',
        note='Rendement du BTP italien de référence à 10 ans. Relevé MTS de 17 h 30 (heure de Paris), conservé chaque jour de cotation. Historique quotidien Countryeconomy jusqu’au 30/09/2026, puis Investing.com du 01 au 05/10/2026. Changements de fournisseur et d’heure de relevé : les séries ne sont pas parfaitement homogènes. Aucun point interpolé.',
        segments=[
            dict(source='Countryeconomy', until='2026-09-30', url='https://countryeconomy.com/bonds/italy'),
            dict(source='Investing.com', start='2026-10-01', until='2026-10-05', url='https://www.investing.com/rates-bonds/italy-10-year-bond-yield-historical-data'),
            dict(source='MTS/Euronext', start='2026-10-06', url='https://www.mtsmarkets.com/'),
        ]),
    'PT': dict(source='Banco de Portugal — BPstat (LSEG)', frequency='quotidienne',
        series='12099459',
        url='https://bpstat.bportugal.pt/data/v1/domains/26/datasets/690b7b36fd36c0dbe249c48cbbc39524?lang=EN&series_ids=12099459',
        note='Rendement des obligations du Trésor à taux fixe et maturité résiduelle de 10 ans, en %. Observations quotidiennes LSEG diffusées par BPstat ; publication le premier jour ouvré de la semaine et le deuxième jour ouvré du mois.'),
    'FR': dict(source='Euronext', frequency='quotidienne',
        series='FM.D.FR.EUR.FR2.BB.FRMOYTEC10.HSTA',
        url='https://webstat.banque-france.fr/export/csv/fr/catalog/FM/FM.D.FR.EUR.FR2.BB.FRMOYTEC10.HSTA',
        note='TEC 10 : taux à échéance constante de 10 ans, calculé par Euronext et rediffusé par la Banque de France. Observation quotidienne, et non moyenne mensuelle.'),
    'DE': dict(source='Deutsche Bundesbank', frequency='quotidienne',
        series='BBSSY.D.REN.EUR.A630.000000WT1010.A',
        url='https://api.statistiken.bundesbank.de/rest/download/BBSSY/D.REN.EUR.A630.000000WT1010.A?format=csv&lang=en',
        note='Rendement de l’obligation fédérale de référence à 10 ans.'),
    'ES': dict(source='Banco de España', frequency='quotidienne', series='D_G0B1F0ZP',
        url='https://www.bde.es/webbe/es/estadisticas/compartido/datos/csv/ti_1_3.csv',
        note='Rendement des obligations de référence à 10 ans sur le marché secondaire.'),
    'BE': dict(source='Banque nationale de Belgique', frequency='quotidienne', series='BE2:DF_IROLOBE2(1.0)/D.10Y.F',
        url='https://nsidisseminate-stat.nbb.be/rest/data/BE2,DF_IROLOBE2,1.0/D.10Y.F?startPeriod=2021-01-01',
        note='Rendement OLO à durée résiduelle fixe de 10 ans.'),
    'GR': dict(source='Banque de Grèce', frequency='quotidienne', series='Greek government securities / 10 years / Yield (%)',
        url='https://www.bankofgreece.gr/en/statistics/financial-markets-and-interest-rates/greek-government-securities',
        note='Rendement des titres d’État à 10 ans. Historique quotidien accumulé depuis la mise en service.'),
}
DAILY_STALE_DAYS = 10
COUNTRYECONOMY_GR_URL = 'https://countryeconomy.com/bonds/greece'
# Same official daily table, tried in order; the data service is the page's own JSON handler.
GREEK_PAGES = [('en', SOURCES['GR']['url']),
               ('el', 'https://www.bankofgreece.gr/statistika/xrhmatopistwtikes-agores/titloi-ellhnikoy-dhmosioy')]
GREEK_DATA_URL = 'https://www.bankofgreece.gr/_layouts/15/Proxy/Proxy.svc/BondValues?lang=en'
GREEK_LABELS = {
    'en': dict(daily='Last 30 trading days', maturity='Maturity (Years)', dates={'Date', 'Month'},
               price='Price', yield_='Yield (%)'),
    'el': dict(daily='Τελευταίες 30 εργάσιμες ημέρες', maturity='Διάρκεια Τίτλου (Έτη)', dates={'Ημερομηνία', 'Μήνας'},
               price='Τιμή', yield_='Απόδοση (%)'),
}
GREEK_MATURITIES = ['3', '5', '7', '10', '15', '20', '30']
TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504}

class Retrieved(NamedTuple):
    points: list
    url: str
    raw: bytes | None = None

class SourceUnavailable(RuntimeError):
    pass

def cell_text(fragment):
    return re.sub(r'\s+', ' ', unescape(re.sub('<[^>]+>', '', fragment))).strip()

def parse_greek_table(text):
    """Read the 10-year yield column of the daily table, in English or Greek; fail closed."""
    for labels in GREEK_LABELS.values():
        tables = [t for t in re.findall(r'<table\b[^>]*>.*?</table>', text, re.S)
                  if labels['maturity'] in cell_text(t) and labels['yield_'] in cell_text(t)]
        if tables:
            break
    else:
        raise ValueError('Greek yield table not found')
    if len(tables) != 1:
        raise ValueError('Ambiguous Greek yield tables')
    table = tables[0]
    head, _, body = table.partition('</thead>')
    if labels['daily'] not in cell_text(head):
        raise ValueError('Greek table is not the daily series')
    header_rows = [[cell_text(c) for c in re.findall(r'<th\b[^>]*>(.*?)</th>', r, re.S)]
                   for r in re.findall(r'<tr\b[^>]*>(.*?)</tr>', head, re.S)]
    maturities = re.findall(r'<th colspan="2">\s*(\d+)\s*</th>', head)
    if maturities != GREEK_MATURITIES:
        raise ValueError('Greek table layout changed')
    columns = [c for c in header_rows[-1] if c not in labels['dates']]
    if not header_rows[-1] or header_rows[-1][0] not in labels['dates'] or columns != [labels['price'], labels['yield_']] * 7:
        raise ValueError('Greek table columns changed')
    points = []
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', body, re.S):
        cells = [cell_text(c) for c in re.findall(r'<td\b[^>]*>(.*?)</td>', row, re.S)]
        if len(cells) == 15 and re.fullmatch(r'\d{2}/\d{2}/\d{4}', cells[0]):
            points.append((datetime.strptime(cells[0], '%d/%m/%Y').date().isoformat(), cells[8]))
    return points

def parse_greek_data(raw):
    """Daily rows of the page's data handler: 7 maturities x (price, yield), 10 years is the 4th pair."""
    days = json.loads(raw.decode('utf-8-sig'))['data']['byDay']
    if not isinstance(days, list) or not days:
        raise ValueError('No Greek daily rows')
    points = []
    for item in days:
        if not re.fullmatch(r'\d{2}/\d{2}/\d{4}', str(item.get('label'))) or len(item.get('values') or []) != 14:
            raise ValueError('Unexpected Greek data layout')
        points.append((datetime.strptime(item['label'], '%d/%m/%Y').date().isoformat(), item['values'][7]))
    return points

def parse(country, raw):
    src = SOURCES[country]
    text = raw.decode('latin1' if country == 'ES' else 'utf-8-sig')
    if country == 'IT':
        rows = {}
        for encoded in re.findall(r'self\.__next_f\.push\((\[.*?\])\)</script>', text, re.S):
            item = json.loads(encoded)
            if len(item) > 1 and isinstance(item[1], str):
                for encoded_row in re.findall(r'\{"__typename":"MTSIndexRow",[^{}]*\}', item[1]):
                    row = json.loads(encoded_row)
                    rows[row['rowId']] = row
        selected = [r for r in rows.values() if r['index_id'] == 'AA_Spread_IT']
        if len(selected) != 1 or not selected[0]['instrument_desc'].startswith('Italy ('):
            raise ValueError('Unexpected MTS Italian 10-year benchmark')
        # The page's technical timestamp is later than the displayed quote time.
        # Use the displayed date and only accept the completed 17:30 snapshot.
        visible = re.sub(r'<script\b[^>]*>.*?</script>', '', text, flags=re.S)
        visible = re.sub(r'\s+', ' ', unescape(re.sub('<[^>]+>', ' ', visible)))
        stamps = set(re.findall(r'Time snapshot:\s*(\d{2}/\d{2}/\d{4})\s*-\s*(\d{1,2}:\d{2}\s*[AP]M)\s*CET/CEST', visible))
        if len(stamps) != 1:
            raise ValueError('Missing or ambiguous MTS snapshot date')
        day, clock = stamps.pop()
        snapshot = datetime.strptime(day + ' ' + clock, '%m/%d/%Y %I:%M %p')
        technical = datetime.fromtimestamp(int(selected[0]['timestamp']) / 1000, ZoneInfo('Europe/Paris'))
        if snapshot.date() != technical.date() or snapshot.strftime('%H:%M') != '17:30' or snapshot.date() < date(2026, 10, 6):
            raise ValueError('MTS snapshot is not a completed daily observation')
        return [(snapshot.date().isoformat(), selected[0]['avg_yield'])]
    if country == 'PT':
        dataset = json.loads(text)
        expected = {'18': '4314', '19': '14', '23': '3482', '29': '3610',
                    '40': '4263', '45': '2740', '63': '349', '70': '3327'}
        series = next(s for s in dataset['extension']['series'] if str(s['id']) == src['series'])
        categories = {str(c['dimension_id']): str(c['category_id']) for c in series['dimension_category']}
        if dataset['class'] != 'dataset' or dataset['version'] != '2.0' or categories != expected:
            raise ValueError('Unexpected BPstat series, maturity, frequency, territory or units')
        ids, sizes = dataset['id'], dataset['size']
        if set(ids) != set(expected) | {'reference_date'} or len(ids) != len(set(ids)) or len(sizes) != len(ids):
            raise ValueError('Unexpected BPstat dimensions')
        indexes = {}
        for dim, size in zip(ids, sizes):
            index = dataset['dimension'][dim]['category']['index']
            indexes[dim] = {str(key): pos for pos, key in enumerate(index)} if isinstance(index, list) else index
            if len(indexes[dim]) != size or sorted(indexes[dim].values()) != list(range(size)):
                raise ValueError('Invalid BPstat dimension index')
        values = dataset['value']
        if isinstance(values, list) and len(values) != math.prod(sizes):
            raise ValueError('Invalid BPstat observation count')
        points = []
        for day, time_pos in indexes['reference_date'].items():
            offset = 0
            for dim, size in zip(ids, sizes):
                pos = time_pos if dim == 'reference_date' else indexes[dim][expected[dim]]
                offset = offset * size + pos
            value = values[offset] if isinstance(values, list) else values.get(str(offset))
            if value is not None:
                points.append((day, value))
        return points
    if country == 'FR':
        rows = list(csv.DictReader(io.StringIO(text), delimiter=';'))
        expected_frequency = 'D' if src['frequency'] == 'quotidienne' else 'M'
        if not rows or any(r['series_key'] != src['series'] or r['FREQ'] != expected_frequency or r['UNIT'] != 'PC' for r in rows):
            raise ValueError('Unexpected Webstat series or units')
        if country == 'FR' and any(r['SOURCE_AGENCY'] != 'EUXT' for r in rows):
            raise ValueError('Unexpected TEC10 provider')
        return [(r['time_period'], r['obs_value']) for r in rows]
    if country == 'DE':
        rows = list(csv.reader(io.StringIO(text)))
        if src['series'] not in rows[0]:
            raise ValueError('Unexpected Bundesbank series')
        return [(r[0], r[1]) for r in rows if len(r) >= 2 and re.fullmatch(r'\d{4}-\d{2}-\d{2}', r[0])]
    if country == 'ES':
        rows = list(csv.reader(io.StringIO(text)))
        col = rows[0].index(src['series'])
        months = {m: i + 1 for i, m in enumerate('ENE FEB MAR ABR MAY JUN JUL AGO SEP OCT NOV DIC'.split())}
        points = []
        for r in rows[1:]:
            match = re.fullmatch(r'(\d{2}) ([A-Z]{3}) (\d{4})', r[0].strip())
            if match:
                day, month, year = match.groups()
                points.append((f'{year}-{months[month]:02d}-{day}', r[col]))
        return points
    if country == 'BE':
        return parse_belgian(text)
    if country == 'GR':
        return parse_greek_table(text)
    raise ValueError('Unsupported country')

BE_ACCEPT = 'application/vnd.sdmx.data+csv;version=1.0.0'
BE_DATAFLOW = ('BE2', 'DF_IROLOBE2', '1.0')
BE_KEY = {'FREQ': 'D', 'IROLOBE2_MATUR': '10Y', 'IROLOBE2_TYPE': 'F'}
BE_CSV_FIELDS = (*BE_KEY, 'TIME_PERIOD', 'OBS_VALUE')
SDMX_NS = {'message': 'http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message',
           'generic': 'http://www.sdmx.org/resources/sdmxml/schemas/v2_1/data/generic',
           'common': 'http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common'}

def check_belgian_key(key, where):
    missing = [k for k in BE_KEY if not key.get(k)]
    if missing:
        raise ValueError(f'BE: missing dimension {",".join(missing)} ({where})')
    wrong = [f'{k}={key[k]}' for k, v in BE_KEY.items() if key[k] != v]
    if wrong:
        raise ValueError(f'BE: unexpected series {",".join(wrong)} ({where}); expected D.10Y.F')

def parse_belgian(text):
    """Official NBB SDMX response for BE2:DF_IROLOBE2(1.0)/D.10Y.F, as SDMX-CSV or SDMX-ML GenericData."""
    body = text.lstrip('\ufeff').strip()
    if not body:
        raise ValueError('BE: empty response')
    head = body[:2000].lower()
    if '<html' in head or '<!doctype html' in head or '<body' in head:
        raise ValueError('BE: HTML page received instead of SDMX data')
    if body.startswith('<'):
        return parse_belgian_xml(body)
    return parse_belgian_csv(body)

def parse_belgian_csv(body):
    header = body.splitlines()[0]
    best = None
    for sep in (',', ';'):
        fields = [f.strip().lstrip('\ufeff').strip() for f in next(csv.reader([header], delimiter=sep))]
        missing = [f for f in BE_CSV_FIELDS if f not in fields]
        if best is None or len(missing) < len(best[2]):
            best = (sep, fields, missing)
    sep, fields, missing = best
    if missing:
        raise ValueError(f'BE: unrecognised format, missing CSV columns {",".join(missing)} (header: {header[:80]!r})')
    if len(set(fields)) != len(fields):
        raise ValueError('BE: duplicated CSV columns')
    reader = csv.reader(io.StringIO(body), delimiter=sep)
    next(reader)
    points = []
    for line, values in enumerate(reader, start=2):
        if not any(v.strip() for v in values):
            continue
        if len(values) != len(fields):
            raise ValueError(f'BE: CSV line {line} has {len(values)} fields instead of {len(fields)}')
        row = {f: v.strip() for f, v in zip(fields, values)}
        if 'DATAFLOW' in row and row['DATAFLOW'] != 'BE2:DF_IROLOBE2(1.0)':
            raise ValueError(f'BE: unexpected dataflow {row["DATAFLOW"]!r} (line {line})')
        check_belgian_key(row, f'line {line}')
        if not row['TIME_PERIOD']:
            raise ValueError(f'BE: missing TIME_PERIOD (line {line})')
        points.append((row['TIME_PERIOD'], row['OBS_VALUE']))
    if not points:
        raise ValueError('BE: CSV without observations')
    return points

def parse_belgian_xml(body):
    if re.search(r'<!(DOCTYPE|ENTITY)', body, re.I):
        raise ValueError('BE: XML with DOCTYPE/ENTITY refused')
    try:
        root = ET.fromstring(body.encode('utf-8'))
    except ET.ParseError as exc:
        raise ValueError(f'BE: invalid XML ({exc})') from None
    local = root.tag.rpartition('}')[2]
    if local == 'Error':
        messages = [' '.join((m.get('code', ''), ' '.join(t.text or '' for t in m.iter() if t.tag.endswith('}Text')))).strip()
                    for m in root.iter() if m.tag.endswith('}ErrorMessage')]
        raise ValueError(f'BE: SDMX error document: {"; ".join(messages)[:120] or "no message"}')
    if root.tag != f'{{{SDMX_NS["message"]}}}GenericData':
        raise ValueError(f'BE: unrecognised XML document {local!r}')
    for ref in root.iterfind('message:Header/message:Structure/common:StructureUsage/Ref', SDMX_NS):
        found = (ref.get('agencyID'), ref.get('id'), ref.get('version'))
        if found != BE_DATAFLOW:
            raise ValueError(f'BE: unexpected dataflow {":".join(str(f) for f in found)}')
    series = root.findall('message:DataSet/generic:Series', SDMX_NS)
    if len(series) != 1:
        raise ValueError(f'BE: {len(series)} series received instead of 1')
    key = {v.get('id'): v.get('value') for v in series[0].iterfind('generic:SeriesKey/generic:Value', SDMX_NS)}
    check_belgian_key(key, 'SeriesKey')
    points = []
    for n, obs in enumerate(series[0].iterfind('generic:Obs', SDMX_NS), start=1):
        dim = obs.find('generic:ObsDimension', SDMX_NS)
        if dim is None or dim.get('id') != 'TIME_PERIOD' or not dim.get('value'):
            raise ValueError(f'BE: observation {n} without TIME_PERIOD')
        value = obs.find('generic:ObsValue', SDMX_NS)
        points.append((dim.get('value'), '' if value is None else value.get('value', '')))
    if not points:
        raise ValueError('BE: XML without observations')
    return points

def validated(points, frequency, today):
    values = {}
    for day, raw in points:
        if str(raw).strip() in ('', '.', '_', '-', '—', '…', 'N/A'):
            continue
        expected = r'\d{4}-\d{2}' if frequency == 'mensuelle' else r'\d{4}-\d{2}-\d{2}'
        if not re.fullmatch(expected, day):
            raise ValueError('Invalid observation date')
        parsed = date.fromisoformat(day + '-01' if len(day) == 7 else day)
        value = float(str(raw).replace(',', '.'))
        if not math.isfinite(value) or not -10 <= value <= 100:
            raise ValueError('Invalid yield')
        if parsed > today:
            raise ValueError('Future observation')
        if parsed >= today - timedelta(days=6 * 366):
            values[day] = value
    if not values:
        raise ValueError('No valid observations')
    return [{'date': d, 'value': v} for d, v in sorted(values.items())]

def http_get(url, accept, attempts=3, delays=(5, 20), sleep=time.sleep, opener=urllib.request.urlopen):
    """Retry transient network failures only; a refusal such as HTTP 403 is final."""
    req = urllib.request.Request(url, headers={'User-Agent': 'Visactu-official-yields/1.0', 'Accept': accept,
                                               'Accept-Language': 'en,el;q=0.8'})
    for attempt in range(attempts):
        try:
            with opener(req, timeout=30) as res:
                raw = res.read(15_000_001)
            if len(raw) > 15_000_000:
                raise ValueError('Oversized response')
            return raw
        except urllib.error.HTTPError as exc:
            if exc.code not in TRANSIENT_HTTP or attempt == attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
            if attempt == attempts - 1:
                raise
        sleep(delays[min(attempt, len(delays) - 1)])

def describe(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return f'HTTP {exc.code}'
    return f'{type(exc).__name__}: {str(exc)[:60]}'

def fetch_greece(today=None, get=http_get):
    """Query both language versions, keep the most recent valid table, then the data service as last resort."""
    today = today or datetime.now(timezone.utc).date()
    candidates, problems = [], []

    def attempt(label, url, accept, parser):
        try:
            raw = get(url, accept)
            points = validated(parser(raw), 'quotidienne', today)
            if (today - date.fromisoformat(points[-1]['date'])).days > DAILY_STALE_DAYS:
                raise ValueError(f"stale, last {points[-1]['date']}")
            candidates.append(Retrieved([(p['date'], p['value']) for p in points], url, raw if url == GREEK_DATA_URL else None))
            print(f'GR {label} {url}: ok, last {points[-1]["date"]}', file=sys.stderr)
        except Exception as exc:
            problems.append(f'{label} {describe(exc)}')
            print(f'GR {label} {url}: {describe(exc)}', file=sys.stderr)

    for label, url in GREEK_PAGES:
        attempt(label, url, 'text/html', lambda raw: parse('GR', raw))
    if not candidates:
        attempt('data', GREEK_DATA_URL, 'application/json', parse_greek_data)
    if not candidates:
        raise SourceUnavailable('Banque de Grèce indisponible (' + '; '.join(problems) + ')')
    return max(candidates, key=lambda c: c.points[-1][0])

def check_greek_data_service(fresh, old, raw):
    """The JSON lacks maturity labels: accept it only if it reproduces the verified stored 10-year values."""
    stored = {p['date']: p['value'] for p in old}
    overlap = [p for p in fresh if p['date'] in stored]
    if (len(overlap) < 3 or len({p['value'] for p in overlap}) < 2
            or max(stored, default='') not in {p['date'] for p in overlap}
            or any(p['value'] != stored[p['date']] for p in overlap)):
        raise ValueError('Greek data service does not match the verified 10-year series')
    # The unlabelled service is only usable when position 7 is the unique match.
    rows = json.loads(raw.decode('utf-8-sig'))['data']['byDay']
    comparable = [r for r in rows if datetime.strptime(r['label'], '%d/%m/%Y').date().isoformat() in stored]
    def matches(col):
        try:
            return all(float(str(r['values'][col]).replace(',', '.')) == stored[datetime.strptime(r['label'], '%d/%m/%Y').date().isoformat()] for r in comparable)
        except (ValueError, TypeError):
            return False
    if [col for col in range(14) if matches(col)] != [7]:
        raise ValueError('Ambiguous Greek data service column')

class CountryeconomyTable(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self.table, self.row, self.cell = [], None, None, None
        self.title, self.heading = [], False

    def handle_starttag(self, tag, attrs):
        if tag in ('title', 'h1'):
            self.heading = True
        if tag == 'table':
            self.table = []
        elif tag == 'tr' and self.table is not None:
            self.row = []
        elif tag in ('th', 'td') and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.heading:
            self.title.append(data)
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('title', 'h1'):
            self.heading = False
        if tag in ('th', 'td') and self.cell is not None:
            self.row.append(' '.join(''.join(self.cell).split()))
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == 'table' and self.table is not None:
            self.tables.append(self.table)
            self.table = None

def parse_countryeconomy_greece(raw):
    parser = CountryeconomyTable()
    parser.feed(raw.decode('utf-8-sig'))
    if not re.search(r'Greek Bonds\s*[-–]\s*10 Years\b', ' '.join(parser.title), re.I):
        raise ValueError('Unexpected Countryeconomy country or maturity')
    tables = [t for t in parser.tables if t and t[0] == ['Date', 'Yield', 'Ch.']]
    if len(tables) != 1:
        raise ValueError('Missing or ambiguous Countryeconomy daily yield table')
    points = {}
    for row in tables[0][1:]:
        # The table can include navigation/footer rows or extra change-icon cells.
        # Only rows with the explicit daily date and percentage columns are observations.
        if not row or not re.fullmatch(r'\d{2}/\d{2}/\d{4}', row[0]):
            if row and re.match(r'\d{1,4}[/.-]\d{1,2}', row[0]):
                raise ValueError('Malformed Countryeconomy observation date')
            continue
        if len(row) < 2 or not re.fullmatch(r'-?\d+(?:\.\d+)?\s*%', row[1]):
            raise ValueError('Unexpected Countryeconomy yield column')
        day = datetime.strptime(row[0], '%m/%d/%Y').date().isoformat()
        value = float(row[1].rstrip('%').strip())
        if day in points and points[day] != value:
            raise ValueError('Conflicting Countryeconomy duplicate')
        points[day] = value
    return list(points.items())

def fetch_countryeconomy_greece(today, get=http_get):
    raw = get(COUNTRYECONOMY_GR_URL, 'text/html', attempts=1)
    points = validated(parse_countryeconomy_greece(raw), 'quotidienne', today)
    if (today - date.fromisoformat(points[-1]['date'])).days > DAILY_STALE_DAYS:
        raise ValueError('Stale Countryeconomy observations')
    return Retrieved([(p['date'], p['value']) for p in points], COUNTRYECONOMY_GR_URL)

def fetch_source(country):
    if country == 'GR':
        return fetch_greece()
    if country == 'BE':
        return fetch_belgium()
    accept = 'application/json' if country == 'PT' else 'text/html' if country == 'IT' else 'text/csv,text/html;q=0.9,*/*;q=0.8'
    req = urllib.request.Request(SOURCES[country]['url'], headers={
        'User-Agent': 'Visactu-official-yields/1.0', 'Accept': accept})
    with urllib.request.urlopen(req, timeout=50) as res:
        raw = res.read(15_000_001)
    if len(raw) > 15_000_000:
        raise ValueError('Oversized response')
    return parse(country, raw)

def fetch_belgium(get=http_get):
    return parse('BE', get(SOURCES['BE']['url'], BE_ACCEPT))

def italian_history():
    """Documented daily backfill; never overlap the MTS segment or interpolate."""
    points = []
    for filename, start, end in [
        ('italy-10y-countryeconomy.csv', '2020-01-01', '2026-09-30'),
        ('italy-10y-investing-recent.csv', '2026-10-01', '2026-10-05'),
    ]:
        with (ROOT / 'sovereign-yields/history' / filename).open() as handle:
            rows = csv.DictReader(handle)
            if rows.fieldnames != ['date', 'yield_percent']:
                raise ValueError('Unexpected Italian history format')
            points.extend((r['date'], r['yield_percent']) for r in rows if start <= r['date'] <= end)
    return points

def collect(previous, fetcher=fetch_source, now=None, fallback=None):
    if fallback is None and fetcher is fetch_source:
        fallback = fetch_countryeconomy_greece
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat()
    data, metadata, failures = {}, {}, []

    def one(country):
        src = SOURCES[country]
        old_meta = previous.get('countries', {}).get(country, {})
        old = previous.get('data', {}).get(country, []) if old_meta.get('series') == src['series'] else []
        meta = {**src, 'checkedAt': stamp, 'lastSuccessAt': old_meta.get('lastSuccessAt') if old_meta.get('series') == src['series'] else None, 'status': 'ok'}
        retrieved_from = raw = None
        fallback_dates = set(old_meta.get('countryeconomyDates', [])) if country == 'GR' else set()
        official_old = [p for p in old if p['date'] not in fallback_dates]
        if country == 'GR' and old_meta.get('countryeconomyCheckedAt'):
            meta['countryeconomyCheckedAt'] = old_meta['countryeconomyCheckedAt']
            meta['countryeconomyStatus'] = old_meta.get('countryeconomyStatus')
        try:
            try:
                result = fetcher(country)
                if isinstance(result, Retrieved):
                    result, retrieved_from, raw = result
                fresh = validated(result, src['frequency'], now.date())
                if official_old and fresh[-1]['date'] < official_old[-1]['date']:
                    raise ValueError('Source returned older data')
                if retrieved_from == GREEK_DATA_URL:
                    check_greek_data_service(fresh, official_old, raw)
                if country == 'GR':
                    if (now.date() - date.fromisoformat(fresh[-1]['date'])).days > DAILY_STALE_DAYS:
                        raise ValueError('Stale official Greek observations')
                    meta['officialStatus'] = 'ok'
            except Exception as official_error:
                if country != 'GR' or fallback is None:
                    raise
                meta['officialStatus'] = 'error'
                meta['officialError'] = describe(official_error)
                checked = meta.get('countryeconomyCheckedAt')
                if checked and now - datetime.fromisoformat(checked) < timedelta(hours=24):
                    if (meta.get('countryeconomyStatus') == 'ok' and old
                            and (now.date() - date.fromisoformat(old[-1]['date'])).days <= DAILY_STALE_DAYS):
                        cached = {**old_meta, **meta, 'lastSuccessAt': old_meta.get('lastSuccessAt'),
                                  'lastObservation': old[-1]['date'], 'retrievedFrom': old_meta.get('retrievedFrom')}
                        cached.pop('error', None)
                        cached['source'] = old_meta.get('source', src['source'])
                        cached['note'] = old_meta.get('note', src['note'])
                        return country, old, cached
                    raise SourceUnavailable('Countryeconomy cooldown (24 hours); official source unavailable') from official_error
                meta['countryeconomyCheckedAt'] = stamp
                meta['countryeconomyStatus'] = 'error'
                result = fallback(now.date())
                fresh = validated(result.points, src['frequency'], now.date())
                if result.url != COUNTRYECONOMY_GR_URL or (now.date() - date.fromisoformat(fresh[-1]['date'])).days > DAILY_STALE_DAYS:
                    raise ValueError('Invalid or stale Countryeconomy fallback')
                if old and fresh[-1]['date'] < old[-1]['date']:
                    raise ValueError('Countryeconomy returned older data')
                retrieved_from = result.url
                # Never replace official observations or silently backfill their historical segment.
                last_official = official_old[-1]['date'] if official_old else ''
                fresh = [p for p in fresh if p['date'] > last_official]
                fallback_dates.update(p['date'] for p in fresh)
                meta['countryeconomyStatus'] = 'ok'
            else:
                if country == 'GR':
                    fallback_dates.difference_update(p['date'] for p in fresh)
            # IT is an explicitly documented composite. Its frozen seed never
            # overlaps MTS dates; all other countries retain a single-source series.
            merged = dict(italian_history()) if country == 'IT' else {}
            merged.update({p['date']: p['value'] for p in old})
            merged.update({p['date']: p['value'] for p in fresh})
            points = validated(merged.items(), src['frequency'], now.date())
            meta['lastSuccessAt'] = stamp
            if country == 'GR':
                meta['retrievedFrom'] = retrieved_from or src['url']
        except Exception as exc:
            points = old
            # A failed first migration preserves honestly labelled monthly data.
            if country in ('PT', 'IT') and not old and old_meta.get('series') == f'FM.M.{country}.EUR.FR2.BB.{country}10YT_RR.YLD':
                points = previous.get('data', {}).get(country, [])
                meta = {**old_meta, 'checkedAt': stamp, 'attemptedSource': src['source']}
            meta['status'] = 'error'
            meta['error'] = type(exc).__name__ + ': ' + str(exc)[:200]
            if country == 'GR':
                meta['retrievedFrom'] = old_meta.get('retrievedFrom') if old else None
                fallback_dates = set(old_meta.get('countryeconomyDates', []))
        if country == 'GR' and fallback_dates:
            meta['countryeconomyDates'] = sorted(fallback_dates & {p['date'] for p in points})
            meta['source'] = 'Banque de Grèce ; secours : Countryeconomy'
            meta['note'] += ' Dates de secours listées dans countryeconomyDates ; les deux fournisseurs peuvent différer.'
            if points and points[-1]['date'] in fallback_dates:
                meta['latestObservationSource'] = 'Countryeconomy'
            else:
                meta['latestObservationSource'] = 'Banque de Grèce'
        meta['lastObservation'] = points[-1]['date'] if points else None
        if points and meta['status'] == 'ok':
            latest = date.fromisoformat(points[-1]['date'] + ('-01' if src['frequency'] == 'mensuelle' else ''))
            limit = 75 if src['frequency'] == 'mensuelle' else DAILY_STALE_DAYS
            if (now.date() - latest).days > limit:
                meta['status'] = 'stale'
        return country, points, meta

    with ThreadPoolExecutor(max_workers=4) as pool:
        for country, points, meta in pool.map(one, SOURCES):
            data[country], metadata[country] = points, meta
            if meta['status'] != 'ok':
                failures.append(country)
    frequencies = {m['frequency'] for m in metadata.values()}
    return dict(schemaVersion=1, maturity='10Y', frequency=next(iter(frequencies)) if len(frequencies) == 1 else 'mixte', mode='per_country',
                source='Euronext/MTS, banques centrales ; Countryeconomy (secours Grèce si utilisé) ; historique Italie : Countryeconomy/Investing.com', fetchedAt=stamp,
                data=data, countries=metadata), failures

def main():
    previous = json.loads(OUTPUT.read_text()) if OUTPUT.exists() else {}
    snapshot, failures = collect(previous)
    if not any(snapshot['data'].values()):
        raise RuntimeError('No data available; existing file not modified')
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT.with_suffix('.tmp')
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(',', ':')) + '\n')
    tmp.replace(OUTPUT)
    for c, m in snapshot['countries'].items():
        print(c, m['lastObservation'], m['status'])
    # Publish last-good values/status before failing the workflow's final health check.
    return 2 if failures else 0

if __name__ == '__main__':
    sys.exit(main())
