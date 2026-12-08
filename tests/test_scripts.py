"""The helpers of the other scripts: download retries, article parsing, pages, report and daily run."""

import argparse
import datetime as dt
import io
import json
import subprocess
import urllib.error
import zipfile

import pytest

import daily
import dates
import dou_fetch
import inlabs
from add_manual import sanitize
from report import compare_emails, email_key, load_manual_clippings
from save_articles import ArticleParser
from scrape import parse_index

# --- dou_fetch ---


def test_retry_delay_prefers_the_server_value_within_a_cap():
    assert dou_fetch.retry_delay(0, '30') == 30
    assert dou_fetch.retry_delay(0, '9999') == dou_fetch.MAX_RETRY_AFTER
    assert dou_fetch.retry_delay(2) == 15
    assert dou_fetch.retry_delay(1, 'Wed, 21 Oct 2026 07:28:00 GMT') == 10


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code):
    return urllib.error.HTTPError('https://example', code, 'error', {}, None)


def fake_urlopen(monkeypatch, outcomes):
    """Make urlopen raise or return each outcome in turn; returns the list of sleeps."""
    outcomes, sleeps = list(outcomes), []

    def urlopen(request, timeout):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResponse(outcome.encode('utf-8'))

    monkeypatch.setattr(dou_fetch.urllib.request, 'urlopen', urlopen)
    return sleeps


def test_transient_failures_are_retried(monkeypatch):
    sleeps = fake_urlopen(monkeypatch, [http_error(503), TimeoutError(), 'página'])
    assert dou_fetch.get_html('https://example', sleep=sleeps.append) == 'página'
    assert sleeps == [5, 10]


def test_client_errors_are_not_retried(monkeypatch):
    sleeps = fake_urlopen(monkeypatch, [http_error(404)])
    with pytest.raises(urllib.error.HTTPError):
        dou_fetch.get_html('https://example', sleep=sleeps.append)
    assert sleeps == []


def test_gives_up_after_the_last_attempt(monkeypatch):
    sleeps = fake_urlopen(monkeypatch, [http_error(500)] * dou_fetch.ATTEMPTS)
    with pytest.raises(urllib.error.HTTPError):
        dou_fetch.get_html('https://example', sleep=sleeps.append)
    assert len(sleeps) == dou_fetch.ATTEMPTS - 1


# --- save_articles ---


def test_article_parser_keeps_only_the_dou_text():
    parser = ArticleParser()
    parser.feed(
        '<div class="menu"><p>Menu</p></div>'
        '<div class="texto-dou"><p class="identifica">PORTARIA Nº 1</p><p>Art. 1º Aprovar&nbsp;o plano.</p>'
        '<div><table><tr><td>Município</td><td>UF</td></tr></table></div><ul><li>item</li></ul></div>'
        '<p>Rodapé</p>'
    )
    parser.flush()
    assert parser.blocks == ['## PORTARIA Nº 1', 'Art. 1º Aprovar\xa0o plano.', 'Município | UF', '- item']


# --- add_manual ---


def test_sanitize_drops_the_email_header():
    exported = '# Clipping DOU-05/01/2026\n\nDe: alguém@exemplo\nPara: equipe\n\n---\n\nCorpo do email.\n'
    assert sanitize(exported) == '# Clipping DOU-05/01/2026\n\n---\n\nCorpo do email.\n'


def test_sanitize_rejects_other_files():
    with pytest.raises(ValueError):
        sanitize('# Outro assunto\n\nsem separador')


# --- report ---

ACT = '[PORTARIA Nº 1](https://www.in.gov.br/web/dou/-/portaria-n-1-123456789)'


def test_manual_clippings_are_keyed_by_edition_date(tmp_path):
    (tmp_path / 'a.md').write_text(f'# Clipping DOU- 05/01/2026\n\n---\n\n{ACT}: Aprova o plano.\n', encoding='utf-8')
    clippings = load_manual_clippings(tmp_path)
    assert list(clippings) == ['05-01-2026']
    assert clippings['05-01-2026']['acts']['123456789']['text'] == 'Aprova o plano.'


def test_email_key_ignores_formatting():
    assert email_key('**Data**\n\n[a](https://in.gov.br/en/web/x)') == email_key(
        'Data [a](https://www.in.gov.br/web/x)'
    )


def test_compare_emails():
    generated = f'{ACT}: Aprova o plano.'
    assert compare_emails(generated, [], {}) is None
    assert compare_emails(generated, [generated], {'123456789': {}}) == 'identical'
    assert compare_emails(generated, ['outro texto'], {'123456789': {}}) == 'same_acts'
    assert compare_emails(generated, ['outro texto'], {}) == 'different'


# --- daily ---


@pytest.mark.parametrize('day, warns', [(dt.date(2026, 11, 2), True), (dt.date(2026, 11, 7), False)])
def test_no_edition_warns_only_on_weekdays(day, warns):
    assert bool(daily.no_edition_warning(day)) is warns


def test_selected_count_counts_act_paragraphs(tmp_path):
    path = tmp_path / 'c.md'
    path.write_text(f'**Brasília - DF.**\n\n{ACT}: a\n\n{ACT}: b\n\nAssinatura\n', encoding='utf-8')
    assert daily.selected_count(path) == 2


def test_summary_is_written_only_on_github_actions(tmp_path, monkeypatch):
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    daily.write_summary(['ignored'])
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    daily.write_summary(['## Clipping', '- Atos: 1'])
    assert summary.read_text(encoding='utf-8') == '## Clipping\n- Atos: 1\n'


def test_output_is_written_only_on_github_actions(tmp_path, monkeypatch):
    monkeypatch.delenv('GITHUB_OUTPUT', raising=False)
    daily.write_output('ignored', 'x')
    output = tmp_path / 'output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    daily.write_output('warning', 'sem atos')
    assert output.read_text(encoding='utf-8') == 'warning=sem atos\n'


def fake_run(monkeypatch, portal_works):
    """Replace daily.run; returns the list of scripts it was asked to run."""
    calls = []

    def run(*args):
        calls.append(args[0])
        if args[0] == 'scrape.py' and not portal_works:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(daily, 'run', run)
    return calls


def test_collect_falls_back_to_inlabs_when_the_portal_fails(tmp_path, monkeypatch):
    monkeypatch.setenv('INLABS_EMAIL', 'a@b')
    monkeypatch.setenv('INLABS_PASSWORD', 'x')
    calls = fake_run(monkeypatch, portal_works=False)
    assert daily.collect('04-12-2026', tmp_path) == 'inlabs'
    assert calls == ['scrape.py', 'inlabs.py']


def test_collect_fails_without_an_inlabs_account(tmp_path, monkeypatch):
    monkeypatch.delenv('INLABS_EMAIL', raising=False)
    fake_run(monkeypatch, portal_works=False)
    with pytest.raises(subprocess.CalledProcessError):
        daily.collect('04-12-2026', tmp_path)


def test_collect_removes_inlabs_texts_once_the_portal_works(tmp_path, monkeypatch):
    calls = fake_run(monkeypatch, portal_works=True)
    (tmp_path / '04-12-2026').mkdir()
    (tmp_path / '04-12-2026' / 'inlabs-1.md').write_text('x', encoding='utf-8')
    (tmp_path / '04-12-2026' / 'portaria-n-1-123456789.md').write_text('x', encoding='utf-8')
    assert daily.collect('04-12-2026', tmp_path) == 'portal'
    assert calls == ['scrape.py']
    assert [path.name for path in (tmp_path / '04-12-2026').iterdir()] == ['portaria-n-1-123456789.md']


# --- inlabs ---

INLABS_MDS = 'Ministério do Desenvolvimento e Assistência Social, Família e Combate à Fome'


def inlabs_xml(id_materia, texto, identifica='', **attrs):
    """One INLABS XML file, trimmed to the attributes and elements inlabs.py reads."""
    attributes = {'idMateria': id_materia, 'pubName': 'DO1', 'pubDate': '04/12/2026', 'numberPage': '80', **attrs}
    head = ' '.join(f'{key}="{value}"' for key, value in attributes.items())
    return (
        f'\ufeff<xml><article {head}><body><Identifica><![CDATA[ {identifica}]]></Identifica><Titulo />'
        f'<Texto><![CDATA[{texto}]]></Texto></body></article></xml>'
    )


def inlabs_zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as package:
        for name, content in files.items():
            package.writestr(name, content.encode('utf-8'))
        package.writestr('foto.jpg', b'')
    return buffer.getvalue()


def test_read_package_joins_split_acts_in_part_order():
    category = f'{INLABS_MDS}/Secretaria Nacional de Assistência Social'
    files = {
        '515_20261204_7-10.xml': inlabs_xml('7', '<p>parte 10</p>'),
        '515_20261204_7-2.xml': inlabs_xml('7', '<p>parte 2</p>'),
        '515_20261204_7-1.xml': inlabs_xml(
            '7',
            '<p class="identifica">PORTARIA Nº 1</p><p>parte 1</p>',
            identifica='PORTARIA Nº 1',
            artCategory=category,
            artType='Portaria',
            pdfPage='http://pesquisa.in.gov.br/imprensa/jsp/visualiza/index.jsp?data=04/12/2026&amp;pagina=80',
        ),
    }
    [(article, markup)] = inlabs.read_package(inlabs_zip(files))
    assert markup.endswith('<p>parte 1</p><p>parte 2</p><p>parte 10</p>')
    assert article['title'] == 'PORTARIA Nº 1'
    assert article['urlTitle'] == 'inlabs-7'
    assert article['hierarchyList'] == [INLABS_MDS, 'Secretaria Nacional de Assistência Social']
    assert article['url'] == 'https://pesquisa.in.gov.br/imprensa/jsp/visualiza/index.jsp?data=04/12/2026&pagina=80'
    assert article['content'] == 'PORTARIA Nº 1 parte 1 parte 2 parte 10'


def test_markdown_matches_save_articles():
    article = {'title': 'PORTARIA Nº 1', 'url': 'u', 'pubDate': 'd', 'pubName': 'DO1', 'hierarchyStr': 'MDS'}
    text = inlabs.markdown(article, '<p class="identifica">PORTARIA Nº 1</p><p>Art. 1º Fica.</p>')
    assert text == (
        '# PORTARIA Nº 1\n\nSource: u\n\nDate: d\n\nSection: DO1\n\nOrganization: MDS\n\n'
        '## PORTARIA Nº 1\n\nArt. 1º Fica.\n'
    )
    assert inlabs.markdown(article, '<p></p>') is None


# --- scrape ---


def reading_page(date_url, articles):
    """A trimmed DOU reading page: the real one embeds the same script element among the site's markup."""
    params = {'dateUrl': date_url, 'section': 'do1', 'jsonArray': articles, 'typeNormDay': {}}
    return (
        '<html><body><div id="portlet">...</div>\n'
        '<script id="params" type="application/json">\n'
        f'{json.dumps(params, ensure_ascii=False)}\n'
        '</script>\n<script>var other = 1;</script></body></html>'
    )


def test_parse_index_reads_the_embedded_articles():
    articles = [{'title': 'PORTARIA Nº 1', 'urlTitle': 'portaria-n-1-123456789', 'hierarchyList': ['MDS']}]
    assert parse_index(reading_page('12-11-2026', articles), dt.date(2026, 11, 12)) == articles


def test_parse_index_rejects_another_date():
    with pytest.raises(RuntimeError, match='Unexpected date'):
        parse_index(reading_page('11-11-2026', []), dt.date(2026, 11, 12))


def test_parse_index_rejects_a_page_without_article_data():
    with pytest.raises(RuntimeError, match='No article data'):
        parse_index('<html><body>Manutenção</body></html>', dt.date(2026, 11, 12))


# --- dates ---


def test_dates_use_the_brazilian_order():
    assert dates.name(dt.date(2026, 11, 2)) == '02-11-2026'
    assert dates.parse('02-11-2026') == dt.date(2026, 11, 2)


def test_dates_reject_the_iso_order():
    with pytest.raises(ValueError):
        dates.parse('2026-11-02')


def test_date_arguments_explain_the_format():
    with pytest.raises(argparse.ArgumentTypeError, match='DD-MM-AAAA'):
        dates.argument('2026-11-02')
