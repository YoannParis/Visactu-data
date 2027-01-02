import io
import json
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from sovereign_yields import (GREEK_DATA_URL, GREEK_PAGES, SOURCES, Retrieved, collect, fetch_greece,
                              http_get, parse, parse_greek_data, validated, check_greek_data_service)

NOW = datetime(2026, 10, 6, tzinfo=timezone.utc)
DEC = datetime(2026, 12, 4, tzinfo=timezone.utc)
FIXTURES = Path(__file__).parent / 'fixtures'
EN_URL, EL_URL = GREEK_PAGES[0][1], GREEK_PAGES[1][1]

def forbidden(url):
    return urllib.error.HTTPError(url, 403, 'Forbidden', {}, io.BytesIO(b'Access Denied'))

def english_page(first=0, last=None):
    """Real English table header with real daily rows from the Bank of Greece data service."""
    head = (FIXTURES / 'GR.html').read_text().partition('</thead>')[0]
    days = json.loads((FIXTURES / 'GR.json').read_text())['data']['byDay'][first:last]
    rows = ''.join('<tr><td>' + d['label'] + '</td>' + ''.join(f'<td>{v}</td>' for v in d['values']) + '</tr>' for d in days)
    return (head + '</thead><tbody>' + rows + '</tbody></table>').encode()

def greek_page():
    return (FIXTURES / 'GR.el.html').read_bytes()

class FakeGet:
    def __init__(self, responses):
        self.responses, self.calls = responses, []

    def __call__(self, url, accept):
        self.calls.append(url)
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response

class CollectorTests(unittest.TestCase):
    def italian_snapshot(self, dates):
        return {'countries': {'IT': {'series': SOURCES['IT']['series']}},
                'data': {'IT': [{'date': day, 'value': 4.372} for day in dates]}}

    def test_mts_replay_and_equal_open_sessions(self):
        previous = self.italian_snapshot(['2026-12-23', '2026-12-25', '2026-12-30', '2027-01-01'])
        def fetch(c):
            return [('2026-12-30', '4.372'), ('2027-01-01', '4.372')] if c == 'IT' else self.fixture(c)
        result, failures = collect(previous, fetch, datetime(2027, 1, 2, tzinfo=timezone.utc))
        self.assertNotIn('IT', failures)
        self.assertEqual(result['countries']['IT']['lastObservation'], '2026-12-30')
        self.assertEqual(result['data']['IT'][-2:], self.italian_snapshot(['2026-12-23', '2026-12-30'])['data']['IT'])

    def test_mts_closed_snapshot(self):
        previous = self.italian_snapshot(['2026-12-30'])
        for day in ('2026-12-31', '2027-01-01', '2027-01-02'):
            with self.subTest(day=day):
                def fetch(c):
                    return [(day, '4.9')] if c == 'IT' else self.fixture(c)
                result, failures = collect(previous, fetch, datetime(2027, 1, 2, tzinfo=timezone.utc))
                self.assertNotIn('IT', failures)
                self.assertEqual(result['countries']['IT']['lastObservation'], '2026-12-30')
                self.assertIsNone(result['countries']['IT']['lastSuccessAt'])

    def test_mts_outage_cleans_cache_only_after_switch(self):
        previous = self.italian_snapshot(['2025-12-25', '2026-12-30', '2027-01-01'])
        def fetch(c):
            if c == 'IT':
                raise OSError('offline')
            return self.fixture(c)
        result, failures = collect(previous, fetch, datetime(2027, 1, 2, tzinfo=timezone.utc))
        self.assertIn('IT', failures)
        self.assertEqual(result['data']['IT'], previous['data']['IT'][:-1])
        self.assertEqual(result['countries']['IT']['lastObservation'], '2026-12-30')

    def fixture(self, c):
        suffix = '.json' if c == 'PT' else '.html' if c in ('GR', 'IT') else '.csv'
        return parse(c, (FIXTURES / (c + suffix)).read_bytes())

    def test_real_official_formats(self):
        expected = {'FR': 4.899, 'IT': 4.524, 'PT': 4.0, 'GR': 4.53}
        for c, src in SOURCES.items():
            points = validated(self.fixture(c), src['frequency'], NOW.date())
            self.assertGreater(len(points), 0)
            if c in expected:
                self.assertAlmostEqual(points[-1]['value'], expected[c], places=4)

    def test_missing_zero_negative_and_invalid(self):
        points = validated([('2026-09-30', ''), ('2026-09-29', '0'), ('2026-09-28', '-0,2')], 'quotidienne', NOW.date())
        self.assertEqual([p['value'] for p in points], [-0.2, 0.0])
        for value in ('NaN', 'Infinity', '1000'):
            with self.assertRaises(ValueError):
                validated([('2026-09-30', value)], 'quotidienne', NOW.date())
        with self.assertRaises(ValueError):
            validated([('2099-01-01', '4')], 'quotidienne', NOW.date())

    def test_failure_preserves_data_and_success_date(self):
        previous, _ = collect({}, self.fixture, NOW)
        def fail(c):
            if c == 'FR':
                raise TimeoutError('test outage')
            return self.fixture(c)
        result, failures = collect(previous, fail, NOW)
        self.assertIn('FR', failures)
        self.assertEqual(previous['data']['FR'], result['data']['FR'])
        self.assertEqual(previous['countries']['FR']['lastSuccessAt'], result['countries']['FR']['lastSuccessAt'])
        self.assertEqual(result['countries']['FR']['status'], 'error')
        self.assertEqual(result['countries']['GR']['status'], 'ok')

    def test_regression_does_not_replace_latest(self):
        previous, _ = collect({}, self.fixture, NOW)
        def old(c):
            return [('2025-01-02', '2')] if c == 'FR' else self.fixture(c)
        result, failures = collect(previous, old, NOW)
        self.assertIn('FR', failures)
        self.assertEqual(result['data']['FR'], previous['data']['FR'])

    def test_series_identity_and_greek_layout(self):
        raw = (FIXTURES / 'FR.csv').read_bytes().replace(b'FM.D.FR', b'FM.M.FR')
        with self.assertRaises(ValueError):
            parse('FR', raw)
        raw = (FIXTURES / 'GR.html').read_bytes().replace(b'colspan="2">10', b'colspan="2">12')
        with self.assertRaises(ValueError):
            parse('GR', raw)

    def test_france_daily_replaces_monthly_history(self):
        previous = {'data': {'FR': [{'date': '2026-09', 'value': 4.4771}]},
                    'countries': {'FR': {'series': 'FM.M.FR.EUR.FR2.BB.FR10YT_RR.YLD',
                                         'lastSuccessAt': '2026-10-02T12:00:00+00:00'}}}
        result, _ = collect(previous, self.fixture, NOW)
        self.assertEqual(result['countries']['FR']['frequency'], 'quotidienne')
        self.assertEqual(result['countries']['FR']['source'], 'Euronext')
        self.assertTrue(all(len(p['date']) == 10 for p in result['data']['FR']))
        self.assertFalse(any(p['date'] == '2026-09' for p in result['data']['FR']))
        self.assertEqual(result['countries']['IT']['frequency'], 'quotidienne')

    def test_italy_daily_history_and_source_boundaries(self):
        previous = {'data': {'IT': [{'date': '2026-09', 'value': 4.3772}]},
                    'countries': {'IT': {'series': 'FM.M.IT.EUR.FR2.BB.IT10YT_RR.YLD'}}}
        result, failures = collect(previous, self.fixture, NOW)
        self.assertNotIn('IT', failures)
        points = result['data']['IT']
        self.assertGreater(len(points), 1500)
        self.assertEqual(len(points), len({p['date'] for p in points}))
        self.assertTrue(all(len(p['date']) == 10 for p in points))
        values = {p['date']: p['value'] for p in points}
        self.assertEqual(values['2026-09-30'], 4.59)  # Countryeconomy, not Investing
        self.assertEqual(values['2026-10-01'], 4.708)  # Investing
        self.assertEqual(values['2026-10-05'], 4.638)
        self.assertEqual(values['2026-10-06'], 4.524)  # MTS, not Investing 4.559
        self.assertEqual(result['frequency'], 'quotidienne')
        self.assertEqual(len(result['countries']['IT']['segments']), 3)

    def test_mts_rejects_wrong_maturity_intraday_or_inconsistent_date(self):
        raw = (FIXTURES / 'IT.html').read_bytes()
        self.assertEqual(parse('IT', raw), [('2026-10-06', '4.524')])
        for before, after in [(b'AA_Spread_IT', b'AA_30ySprd_IT'),
                              (b'5:30 PM', b'4:30 PM'),
                              (b'10/06/2026', b'10/05/2026'),
                              (b'Italy (3.8%', b'Spain (3.8%')]:
            with self.assertRaises(ValueError):
                parse('IT', raw.replace(before, after))

    def test_italy_migration_outage_and_daily_accumulation(self):
        previous = {'data': {'IT': [{'date': '2026-09', 'value': 4.3772}]},
                    'countries': {'IT': {'series': 'FM.M.IT.EUR.FR2.BB.IT10YT_RR.YLD',
                                         'source': 'Banque de France — Webstat', 'frequency': 'mensuelle',
                                         'lastSuccessAt': '2026-10-02T12:00:00+00:00'}}}
        def fail(c):
            if c == 'IT':
                raise TimeoutError('MTS outage')
            return self.fixture(c)
        fallback, _ = collect(previous, fail, NOW)
        self.assertEqual(fallback['data']['IT'], previous['data']['IT'])
        self.assertEqual(fallback['countries']['IT']['frequency'], 'mensuelle')
        self.assertEqual(fallback['frequency'], 'mixte')
        daily, _ = collect(fallback, self.fixture, NOW)
        outage, _ = collect(daily, fail, NOW)
        self.assertEqual(outage['data']['IT'], daily['data']['IT'])
        self.assertEqual(outage['countries']['IT']['lastSuccessAt'], daily['countries']['IT']['lastSuccessAt'])
        def next_day(c):
            return [('2026-10-07', '4.5')] if c == 'IT' else self.fixture(c)
        updated, _ = collect(daily, next_day, datetime(2026, 10, 7, tzinfo=timezone.utc))
        self.assertEqual(updated['data']['IT'][-2:], [{'date': '2026-10-06', 'value': 4.524}, {'date': '2026-10-07', 'value': 4.5}])

    def test_bpstat_selects_daily_ten_year_series(self):
        self.assertEqual(self.fixture('PT'), [('2026-10-01', 4.03), ('2026-10-02', 3.95), ('2026-10-05', 4.0)])
        for dim in (18, 40, 45, 63, 70):
            body = json.loads((FIXTURES / 'PT.json').read_text())
            series = next(s for s in body['extension']['series'] if s['id'] == 12099459)
            next(c for c in series['dimension_category'] if c['dimension_id'] == dim)['category_id'] = -1
            with self.assertRaises(ValueError):
                parse('PT', json.dumps(body).encode())

    def test_bpstat_sparse_missing_zero_negative_and_index_map(self):
        body = json.loads((FIXTURES / 'PT.json').read_text())
        body['value'] = {'15': 0, '16': -0.2}
        for dim in body['dimension'].values():
            dim['category']['index'] = {key: i for i, key in enumerate(dim['category']['index'])}
        self.assertEqual(parse('PT', json.dumps(body).encode()), [('2026-10-01', 0), ('2026-10-02', -0.2)])

    def test_portugal_migration_and_outage_preserve_correct_metadata(self):
        previous = {'data': {'PT': [{'date': '2026-09', 'value': 3.8608}]},
                    'countries': {'PT': {'series': 'FM.M.PT.EUR.FR2.BB.PT10YT_RR.YLD',
                                         'frequency': 'mensuelle', 'source': 'Banque de France — Webstat',
                                         'lastSuccessAt': '2026-10-02T12:00:00+00:00'}}}
        def fail(c):
            if c == 'PT':
                raise PermissionError('HTTP 403')
            return self.fixture(c)
        fallback, failures = collect(previous, fail, NOW)
        self.assertIn('PT', failures)
        self.assertEqual(fallback['data']['PT'], previous['data']['PT'])
        self.assertEqual(fallback['countries']['PT']['frequency'], 'mensuelle')
        self.assertEqual(fallback['countries']['PT']['source'], 'Banque de France — Webstat')
        daily, _ = collect(fallback, self.fixture, NOW)
        self.assertEqual(daily['countries']['PT']['frequency'], 'quotidienne')
        self.assertEqual(daily['countries']['PT']['series'], '12099459')
        self.assertTrue(all(len(p['date']) == 10 for p in daily['data']['PT']))
        outage, _ = collect(daily, fail, NOW)
        self.assertEqual(outage['data']['PT'], daily['data']['PT'])
        self.assertEqual(outage['countries']['PT']['frequency'], 'quotidienne')
        self.assertEqual(outage['countries']['PT']['lastSuccessAt'], daily['countries']['PT']['lastSuccessAt'])

class GreekCollectorTests(unittest.TestCase):
    def others(self, c):
        suffix = '.json' if c == 'PT' else '.html' if c == 'IT' else '.csv'
        return parse(c, (FIXTURES / (c + suffix)).read_bytes())

    def previous_until_26_november(self):
        days = [('2026-11-20', 4.25), ('2026-11-23', 4.22), ('2026-11-24', 4.16), ('2026-11-25', 4.14), ('2026-11-26', 4.16)]
        return {'data': {'GR': [{'date': d, 'value': v} for d, v in days]},
                'countries': {'GR': {'series': SOURCES['GR']['series'], 'lastSuccessAt': '2026-11-27T19:48:49+00:00',
                                     'retrievedFrom': EN_URL}}}

    def collect_greece(self, previous, get, now=DEC):
        return collect(previous, lambda c: fetch_greece(now.date(), get) if c == 'GR' else self.others(c), now)

    def test_english_and_greek_tables_give_the_same_ten_year_series(self):
        english = dict(parse('GR', (FIXTURES / 'GR.html').read_bytes()))
        greek = parse('GR', greek_page())
        self.assertEqual(greek, [('2026-10-01', '4,53'), ('2026-09-30', '4,43'), ('2026-09-29', '4,46'), ('2026-09-28', '4,47')])
        for day, value in greek:
            if day in english:
                self.assertEqual(english[day], value)

    def test_layout_maturity_and_units_are_checked_in_both_languages(self):
        en, el = (FIXTURES / 'GR.html').read_bytes(), greek_page()
        for raw, before, after in [
            (en, b'colspan="2">10', b'colspan="2">12'), (el, b'colspan="2">10', b'colspan="2">12'),
            (en, b'<th colspan="2">7</th>\n                                    <th colspan="2">10</th>', b'<th colspan="2">10</th><th colspan="2">7</th>'),
            (en, b'<th>Price</th>', b'<th>Yield (%)</th>'), (el, '<th>Τιμή</th>'.encode(), '<th>Απόδοση (%)</th>'.encode()),
            (en, b'Last 30 trading days', b'Monthly averages'), (el, 'Τελευταίες 30 εργάσιμες ημέρες'.encode(), b'X'),
            (el, 'Απόδοση (%)'.encode(), 'Απόδοση (bp)'.encode()),
        ]:
            with self.subTest(after=after):
                with self.assertRaises(ValueError):
                    parse('GR', raw.replace(before, after))

    def test_data_service_rows_and_invalid_values(self):
        raw = (FIXTURES / 'GR.json').read_bytes()
        self.assertEqual(parse_greek_data(raw)[0], ('2026-12-03', '4,14'))
        body = json.loads(raw)
        body['data']['byDay'][0]['values'].pop()
        with self.assertRaises(ValueError):
            parse_greek_data(json.dumps(body).encode())
        body = json.loads(raw)
        body['data']['byDay'][0]['label'] = 'November 2026'
        with self.assertRaises(ValueError):
            parse_greek_data(json.dumps(body).encode())
        for value in ('abc', '450', 'NaN'):
            with self.assertRaises(ValueError):
                validated([('2026-12-03', value)], 'quotidienne', DEC.date())

    def test_retries_are_spaced_for_network_errors_but_not_for_403(self):
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def opener_for(errors):
            calls = []
            def opener(req, timeout):
                calls.append(req.full_url)
                if errors:
                    raise errors.pop(0)
                return Response(b'ok')
            return opener, calls

        sleeps = []
        opener, calls = opener_for([urllib.error.URLError('reset'), TimeoutError('slow')])
        self.assertEqual(http_get(EN_URL, 'text/html', sleep=sleeps.append, opener=opener), b'ok')
        self.assertEqual((len(calls), sleeps), (3, [5, 20]))
        sleeps.clear()
        opener, calls = opener_for([urllib.error.HTTPError(EN_URL, 503, 'busy', {}, None)])
        self.assertEqual(http_get(EN_URL, 'text/html', sleep=sleeps.append, opener=opener), b'ok')
        self.assertEqual((len(calls), sleeps), (2, [5]))
        sleeps.clear()
        opener, calls = opener_for([forbidden(EN_URL)])
        with self.assertRaises(urllib.error.HTTPError):
            http_get(EN_URL, 'text/html', sleep=sleeps.append, opener=opener)
        self.assertEqual((len(calls), sleeps), (1, []))
        opener, calls = opener_for([urllib.error.URLError('down')] * 3)
        with self.assertRaises(urllib.error.URLError):
            http_get(EN_URL, 'text/html', sleep=sleeps.append, opener=opener)
        self.assertEqual(len(calls), 3)

    def test_403_on_english_page_switches_to_greek_page(self):
        get = FakeGet({EN_URL: forbidden(EN_URL), EL_URL: greek_page()})
        result = fetch_greece(NOW.date(), get)
        self.assertEqual(result.url, EL_URL)
        self.assertEqual(result.points[-1], ('2026-10-01', 4.53))
        self.assertEqual(get.calls, [EN_URL, EL_URL])

    def test_parser_failure_or_stale_english_page_switches_to_greek_page(self):
        for primary in (b'<html>maintenance</html>', english_page(0, 0)):
            get = FakeGet({EN_URL: primary, EL_URL: greek_page()})
            self.assertEqual(fetch_greece(NOW.date(), get).url, EL_URL)
        get = FakeGet({EN_URL: (FIXTURES / 'GR.html').read_bytes(), EL_URL: english_page()})
        self.assertEqual(fetch_greece(DEC.date(), get).url, EL_URL)

    def test_most_recent_page_wins_and_english_wins_ties(self):
        get = FakeGet({EN_URL: english_page(2), EL_URL: english_page()})
        self.assertEqual(fetch_greece(DEC.date(), get).url, EL_URL)
        get = FakeGet({EN_URL: english_page(), EL_URL: english_page(1)})
        self.assertEqual(fetch_greece(DEC.date(), get).url, EN_URL)
        get = FakeGet({EN_URL: english_page(), EL_URL: english_page()})
        self.assertEqual(fetch_greece(DEC.date(), get).url, EN_URL)
        self.assertNotIn(GREEK_DATA_URL, get.calls)

    def test_recovery_after_outage_fills_the_gap_without_duplicates(self):
        previous = self.previous_until_26_november()
        outage, failures = self.collect_greece(previous, FakeGet({EN_URL: forbidden(EN_URL), EL_URL: forbidden(EL_URL),
                                                                  GREEK_DATA_URL: forbidden(GREEK_DATA_URL)}))
        self.assertIn('GR', failures)
        self.assertEqual(outage['data']['GR'], previous['data']['GR'])
        meta = outage['countries']['GR']
        self.assertEqual(meta['status'], 'error')
        self.assertIn('en HTTP 403', meta['error'])
        self.assertIn('el HTTP 403', meta['error'])
        self.assertEqual(meta['lastSuccessAt'], previous['countries']['GR']['lastSuccessAt'])
        self.assertEqual(meta['retrievedFrom'], EN_URL)

        recovered, failures = self.collect_greece(outage, FakeGet({EN_URL: forbidden(EN_URL), EL_URL: english_page()}))
        self.assertNotIn('GR', failures)
        points = recovered['data']['GR']
        self.assertEqual(points[:5], previous['data']['GR'])
        self.assertEqual(len(points), len({p['date'] for p in points}))
        self.assertEqual(points[5:], [{'date': d, 'value': v} for d, v in [
            ('2026-11-27', 4.14), ('2026-11-30', 4.10), ('2026-12-01', 4.11), ('2026-12-02', 4.17), ('2026-12-03', 4.14)]])
        self.assertEqual(recovered['countries']['GR']['retrievedFrom'], EL_URL)
        self.assertEqual(recovered['countries']['GR']['status'], 'ok')
        self.assertNotIn('error', recovered['countries']['GR'])

    def test_data_service_is_last_resort_and_must_match_verified_history(self):
        blocked = {EN_URL: forbidden(EN_URL), EL_URL: forbidden(EL_URL), GREEK_DATA_URL: (FIXTURES / 'GR.json').read_bytes()}
        result, failures = self.collect_greece(self.previous_until_26_november(), FakeGet(blocked))
        self.assertNotIn('GR', failures)
        self.assertEqual(result['countries']['GR']['retrievedFrom'], GREEK_DATA_URL)
        self.assertEqual(result['data']['GR'][-1], {'date': '2026-12-03', 'value': 4.14})
        mismatched = self.previous_until_26_november()
        mismatched['data']['GR'][-1]['value'] = 4.41
        result, failures = self.collect_greece(mismatched, FakeGet(blocked))
        self.assertIn('GR', failures)
        self.assertEqual(result['data']['GR'], mismatched['data']['GR'])
        result, failures = self.collect_greece({}, FakeGet(blocked))
        self.assertIn('GR', failures)

    def test_unlabelled_service_rejects_ambiguous_column(self):
        raw = (FIXTURES / 'GR.json').read_bytes()
        old = self.previous_until_26_november()['data']['GR']
        fresh = validated(parse_greek_data(raw), 'quotidienne', DEC.date())
        check_greek_data_service(fresh, old, raw)
        body = json.loads(raw)
        for row in body['data']['byDay']:
            row['values'][9] = row['values'][7]
        with self.assertRaises(ValueError):
            check_greek_data_service(fresh, old, json.dumps(body).encode())
        with self.assertRaises(ValueError):
            check_greek_data_service(fresh, old + [{'date': '2026-11-28', 'value': 4.12}], raw)

    def test_greek_change_leaves_other_countries_untouched(self):
        get = FakeGet({EN_URL: forbidden(EN_URL), EL_URL: forbidden(EL_URL), GREEK_DATA_URL: forbidden(GREEK_DATA_URL)})
        result, _ = self.collect_greece({}, get, NOW)
        for c in SOURCES:
            if c != 'GR':
                self.assertNotIn('retrievedFrom', result['countries'][c])
                self.assertEqual(result['countries'][c]['url'], SOURCES[c]['url'])

class CountryeconomyFallbackTests(unittest.TestCase):
    def test_parser(self):
        from sovereign_yields import parse_countryeconomy_greece
        html = b'<h1>Greek Bonds - 10 Years</h1><table><tr><th>Date</th><th>Yield</th><th>Ch.</th></tr><tr><td>12/04/2026</td><td>4.10%</td><td>-0.04</td></tr></table>'
        self.assertEqual(parse_countryeconomy_greece(html), [('2026-12-04', 4.1)])
        extra = html.replace(b'<td>-0.04</td>', b'<td></td><td>-0.04</td>').replace(b'</table>', b'<tr><td colspan="3">Previous month</td></tr></table>')
        self.assertEqual(parse_countryeconomy_greece(extra), [('2026-12-04', 4.1)])
        for old, new in [(b'10 Years', b'5 Years'), (b'4.10%', b'4.10'), (b'Greek Bonds', b'Italian Bonds')]:
            with self.assertRaises(ValueError):
                parse_countryeconomy_greece(html.replace(old, new))

    def test_fallback_rate_limit_and_official_recovery(self):
        from sovereign_yields import COUNTRYECONOMY_GR_URL
        from datetime import timedelta
        previous = GreekCollectorTests().previous_until_26_november()
        calls = []
        def fallback(today):
            calls.append(today)
            return Retrieved([('2026-11-26', 9.0), ('2026-12-03', 4.14)], COUNTRYECONOMY_GR_URL)
        def unavailable(c):
            if c == 'GR':
                raise TimeoutError('official unavailable')
            return GreekCollectorTests().others(c)
        r, failures = collect(previous, unavailable, DEC, fallback)
        self.assertNotIn('GR', failures)
        self.assertEqual(r['data']['GR'][-2]['value'], 4.16)
        self.assertEqual(r['countries']['GR']['countryeconomyDates'], ['2026-12-03'])
        self.assertEqual(r['countries']['GR']['officialStatus'], 'error')
        cached, failures = collect(r, unavailable, DEC + timedelta(hours=23), fallback)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cached['countries']['GR']['lastSuccessAt'], r['countries']['GR']['lastSuccessAt'])
        self.assertEqual(cached['countries']['GR']['source'], r['countries']['GR']['source'])
        self.assertNotIn('GR', failures)
        r2, _ = collect(cached, unavailable, DEC + timedelta(hours=24), fallback)
        self.assertEqual(len(calls), 2)
        def recovered(c):
            return [('2026-12-03', 4.15)] if c == 'GR' else GreekCollectorTests().others(c)
        r3, failures = collect(r2, recovered, DEC + timedelta(hours=25), fallback)
        self.assertNotIn('GR', failures)
        self.assertEqual(len(calls), 2)
        self.assertEqual(r3['data']['GR'][-1]['value'], 4.15)
        self.assertNotIn('countryeconomyDates', r3['countries']['GR'])

    def test_failed_fallback_is_also_throttled(self):
        from datetime import timedelta
        calls = []
        def fallback(today):
            calls.append(today)
            raise TimeoutError('fallback unavailable')
        def unavailable(c):
            if c == 'GR':
                raise TimeoutError('official unavailable')
            return GreekCollectorTests().others(c)
        previous = GreekCollectorTests().previous_until_26_november()
        r, failures = collect(previous, unavailable, DEC, fallback)
        self.assertIn('GR', failures)
        r2, failures = collect(r, unavailable, DEC + timedelta(hours=1), fallback)
        self.assertIn('GR', failures)
        self.assertEqual(len(calls), 1)
        self.assertEqual(r2['data']['GR'], previous['data']['GR'])

if __name__ == '__main__':
    unittest.main()
