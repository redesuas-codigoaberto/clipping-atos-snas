#!/usr/bin/env python3
"""Collect one DOU edition from INLABS, the Imprensa Nacional's XML service, when the DOU portal is down.

Writes the same day index as scrape.py and, for each candidate act, the same Markdown as save_articles.py,
so clipping.py and report.py work unchanged. Needs an INLABS account in the INLABS_EMAIL and INLABS_PASSWORD
environment variables.

The acts get `urlTitle` 'inlabs-<idMateria>' and link to their page in the DOU PDF viewer: INLABS ids differ
from the portal's, and the portal's article pages are what is down.
"""

import argparse
import datetime as dt
import html
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from http.cookiejar import CookieJar
from pathlib import Path
from zoneinfo import ZoneInfo

import dates
from clipping import is_candidate
from dou_fetch import ATTEMPTS, RETRY_STATUSES, TIMEOUT, retry_delay
from save_articles import ArticleParser

BASE = 'https://inlabs.in.gov.br'
HEADERS = {'User-Agent': 'Mozilla/5.0'}
# INLABS asks scripted downloads to send this header (its own download example does).
DOWNLOAD_HEADERS = {**HEADERS, 'origem': '736372697074'}
ZIP_LINK = re.compile(r'dl=([^"&]+\.zip)')
# Long acts come split in files named <prefix>_<idMateria>-<part>.xml.
PART = re.compile(r'-(\d+)\.xml$')
# The portal's index keeps the start of each act as its `content`; this mimics its length.
CONTENT_LENGTH = 400


class Session:
    """A logged-in INLABS session; requests are retried like dou_fetch.get_bytes."""

    def __init__(self, email, password, sleep=time.sleep):
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        self.sleep = sleep
        form = urllib.parse.urlencode({'email': email, 'password': password}).encode()
        self.get(f'{BASE}/logar.php', data=form)

    def get(self, url, data=None, headers=HEADERS):
        request = urllib.request.Request(url, data=data, headers=headers)
        for attempt in range(ATTEMPTS):
            last = attempt == ATTEMPTS - 1
            try:
                with self.opener.open(request, timeout=TIMEOUT) as response:
                    return response.geturl(), response.read()
            except urllib.error.HTTPError as exc:
                if exc.code not in RETRY_STATUSES or last:
                    raise
                self.sleep(retry_delay(attempt, exc.headers.get('Retry-After')))
            except (TimeoutError, OSError):
                if last:
                    raise
                self.sleep(retry_delay(attempt))
        raise AssertionError('unreachable')

    def zip_names(self, date):
        """The XML packages INLABS lists for `date` (one per section and extra edition; none on days off)."""
        url, body = self.get(f'{BASE}/index.php?p={date:%Y-%m-%d}')
        page = body.decode('utf-8', 'replace')
        # Without a valid session INLABS sends the login form instead of the file list.
        if 'logout.php' not in page:
            raise RuntimeError(f'INLABS login failed (got {url}); check INLABS_EMAIL and INLABS_PASSWORD')
        return sorted(set(ZIP_LINK.findall(html.unescape(page))))

    def download(self, date, name):
        query = urllib.parse.urlencode({'p': f'{date:%Y-%m-%d}', 'dl': name})
        _, body = self.get(f'{BASE}/index.php?{query}', headers=DOWNLOAD_HEADERS)
        if not body.startswith(b'PK'):
            raise RuntimeError(f'INLABS did not send a zip for {name}')
        return body


def plain_text(markup):
    text = re.sub(r'<[^>]+>', ' ', markup)
    return re.sub(r'\s+', ' ', html.unescape(text)).strip()


def child_text(body, tag):
    element = body.find(tag)
    return (element.text or '').strip() if element is not None else ''


def read_package(data):
    """The acts in one INLABS zip, as (article, body HTML) pairs, with split acts joined in part order."""
    parts = {}
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        for name in package.namelist():
            if not name.endswith('.xml'):
                continue
            root = ET.fromstring(package.read(name).decode('utf-8-sig'))
            article = root.find('article')
            match = PART.search(name)
            parts.setdefault(article.get('idMateria'), []).append((int(match[1]) if match else 0, article))
    acts = []
    for id_materia, pieces in parts.items():
        pieces.sort(key=lambda piece: piece[0])
        first = pieces[0][1]
        body = first.find('body')
        markup = ''.join(child_text(piece.find('body'), 'Texto') for _, piece in pieces)
        title = child_text(body, 'Identifica') or child_text(body, 'Titulo') or first.get('name', '')
        category = first.get('artCategory', '')
        text = plain_text(markup)
        article = {
            'pubName': first.get('pubName', ''),
            'urlTitle': f'inlabs-{id_materia}',
            'numberPage': first.get('numberPage', ''),
            'title': re.sub(r'\s+', ' ', title).strip(),
            'pubDate': first.get('pubDate', ''),
            'content': text[:CONTENT_LENGTH] + ('...' if len(text) > CONTENT_LENGTH else ''),
            'editionNumber': first.get('editionNumber', ''),
            'artType': first.get('artType', ''),
            'hierarchyStr': category,
            'hierarchyList': [level.strip() for level in category.split('/') if level.strip()],
            'url': first.get('pdfPage', '').replace('http://', 'https://', 1),
        }
        acts.append((article, markup))
    return acts


def markdown(article, markup):
    """The act as save_articles.py writes it, or None when INLABS has no text for it (image-only acts)."""
    parser = ArticleParser()
    parser.feed(f'<div class="texto-dou">{markup}</div>')
    parser.flush()
    if not parser.blocks:
        return None
    header = [
        f'# {article["title"]}',
        f'Source: {article["url"]}',
        f'Date: {article["pubDate"]}',
        f'Section: {article["pubName"]}',
        f'Organization: {article["hierarchyStr"]}',
    ]
    return '\n\n'.join([*header, *parser.blocks]) + '\n'


def collect(session, date, output_dir):
    """Write the day index and the candidates' Markdown; returns the index path."""
    day = dates.name(date)
    articles, saved = [], 0
    for name in session.zip_names(date):
        acts = read_package(session.download(date, name))
        print(f'{name}: {len(acts)} articles')
        for article, markup in acts:
            articles.append(article)
            text = markdown(article, markup) if is_candidate(article) else None
            if text:
                (output_dir / day).mkdir(parents=True, exist_ok=True)
                (output_dir / day / f'{article["urlTitle"]}.md').write_text(text, encoding='utf-8')
                saved += 1
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f'{day}.json'
    candidates = [article for article in articles if is_candidate(article)]
    index = {'date': day, 'source': 'inlabs', 'count': len(articles), 'articles': candidates}
    path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'{path} ({saved} articles saved)')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--date', type=dates.argument, default=dt.datetime.now(ZoneInfo('America/Sao_Paulo')).date())
    parser.add_argument('--output-dir', type=Path, default=Path('data'))
    args = parser.parse_args()
    email, password = os.environ.get('INLABS_EMAIL'), os.environ.get('INLABS_PASSWORD')
    if not email or not password:
        parser.error('set INLABS_EMAIL and INLABS_PASSWORD')
    collect(Session(email, password), args.date, args.output_dir)


if __name__ == '__main__':
    main()
