"""Snapshot the published Bag'Em site into its replacement Git repository."""

import concurrent.futures
from datetime import datetime, timezone
import html
import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup, Comment


ROOT = Path.cwd()
ORIGIN = 'https://tampafloridafishingguide.com'
HOSTS = {'tampafloridafishingguide.com', 'www.tampafloridafishingguide.com'}
HAND_BUILT = {'/', '/book/', '/rates/'}
REDIRECTS = {
    '/book-now-test/': '/book/',
    '/guide-to-summer-fishing-in-tampa-bay/': '/inshore-fishing-tampa-bay-this-summer/',
}
ALLOWED = set('a abbr b blockquote br caption code col colgroup dd details div dl dt em figcaption figure h1 h2 h3 h4 h5 h6 hr i img li mark ol p pre s section small span strong sub summary sup table tbody td th thead tfoot tr u ul time iframe video source'.split())
MEDIA = {'.avif', '.gif', '.jpg', '.jpeg', '.png', '.webp', '.pdf', '.mp4', '.webm'}
PLAYER_HOSTS = {'www.youtube.com', 'www.youtube-nocookie.com', 'player.vimeo.com', 'booking.unfairsoftware.com'}
NAV = [('Charters', '/tampa-fishing-trips/'), ('Rates', '/rates/'), ('Reviews', '/testimonials/'), ('About', '/about-capt-bucky-goldman/'), ('Photos', '/gallery/'), ('Blog', '/blog/'), ('FAQs', '/faqs/'), ('Contact', '/contact-us/')]
ARCHIVE_PATH = re.compile(r'^/(?:(?:author|category|tag)/[^/]+(?:/page/[0-9]+)?|(?:blog/)?page/[0-9]+|[0-9]{4}(?:/[0-9]{2}){0,2}(?:/page/[0-9]+)?)/$')
SOCIAL_LINKS = '''<div class="social-links" aria-label="Social media"><a href="https://www.facebook.com/BagemFishingCharters" aria-label="Facebook"><svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 2h-3a5 5 0 0 0-5 5v3H7v4h3v8h4v-8h3l1-4h-4V7a1 1 0 0 1 1-1h3z"></path></svg></a><a href="https://www.instagram.com/bagemfishingcharters/" aria-label="Instagram"><svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="20" height="20" rx="5"></rect><path d="M16 11.37A4 4 0 1 1 12.63 8 4 4 0 0 1 16 11.37z"></path><line x1="17.5" y1="6.5" x2="17.51" y2="6.5"></line></svg></a></div>'''
IMAGE_SIZE = re.compile(r'-[0-9]+x[0-9]+(?=-[0-9]+$|$)')


class LegacyRedirect(ValueError):
    def __init__(self, source, destination):
        self.destination = destination
        super().__init__(f'{source} redirects to {destination}')


def fetch(url, max_bytes=20_000_000):
    request = Request(url, headers={'User-Agent': 'BagEmSiteMigration/1.0'})
    for attempt in range(4):
        try:
            with urlopen(request, timeout=30) as response:
                if urlsplit(response.url).hostname not in HOSTS:
                    raise ValueError(f'Unexpected source: {response.url}')
                result = response.read(max_bytes + 1)
                if len(result) > max_bytes:
                    raise ValueError(f'Resource exceeds {max_bytes} bytes: {url}')
                return result, response.url, response.headers.get_content_type()
        except HTTPError as error:
            if error.code not in {403, 429, 500, 502, 503, 504} or attempt == 3:
                raise
        except (TimeoutError, URLError, ConnectionError):
            if attempt == 3:
                raise
        time.sleep(1.5 * (attempt + 1))


def relative_file(path):
    decoded = unquote(path)
    parts = decoded.strip('/').split('/')
    if not decoded.startswith('/') or '\\' in decoded or ':' in decoded or any(part in {'.', '..', '.git', '.github'} or not part for part in parts):
        raise ValueError(f'Unsafe path: {path}')
    return Path(*parts)


def route_file(path):
    return ROOT / relative_file(path) / 'index.html' if path != '/' else ROOT / 'index.html'


def sitemap(source):
    root = ET.fromstring(fetch(source, 4_000_000)[0])
    records = []
    for element in root:
        loc = element.findtext('{*}loc')
        if not loc or urlsplit(loc).hostname not in HOSTS:
            continue
        if element.tag.endswith('}sitemap'):
            records.extend(sitemap(loc))
        elif element.tag.endswith('}url'):
            records.append((urlsplit(loc).path, element.findtext('{*}lastmod', '')))
    return records


def public_url(base, value, assets):
    if not value or value.startswith('#'):
        return value
    parsed = urlsplit(urljoin(base, value))
    if parsed.scheme in {'mailto', 'tel'}:
        return value
    if parsed.scheme not in {'https', 'http'} or not parsed.hostname or parsed.username:
        return None
    if parsed.hostname not in HOSTS:
        return parsed.geturl()
    if parsed.path.startswith('/wp-content/uploads/') and Path(parsed.path).suffix.lower() in MEDIA:
        relative_file(parsed.path)
        assets.add(parsed.path)
    return urlunsplit(('', '', parsed.path, parsed.query, parsed.fragment))


def metadata(soup, key):
    tag = soup.find('meta', attrs={'name': key}) or soup.find('meta', property=key)
    return tag.get('content', '') if tag else ''


def snapshot(path):
    source = ORIGIN + path
    raw, final_url, content_type = fetch(source)
    if urlsplit(final_url).path != path:
        raise LegacyRedirect(path, urlsplit(final_url).path)
    if content_type != 'text/html':
        raise ValueError(f'Unexpected result for {path}: {final_url} ({content_type})')
    soup = BeautifulSoup(raw, 'html.parser')
    headings = soup.select('h1')
    title = soup.title.get_text(' ', strip=True) if soup.title else ''
    if not title:
        raise ValueError(f'Missing page title: {path}')
    archive_links = set()
    for link in soup.select('a[href]'):
        linked = urlsplit(urljoin(source, link['href']))
        if linked.hostname in HOSTS and not linked.query and ARCHIVE_PATH.fullmatch(linked.path):
            archive_links.add(linked.path)
    content = (soup.select_one('.elementor-widget-theme-post-content') or soup.select_one('.entry-content')
               or soup.select_one('main, [role=main]') or soup.select_one('.elementor-location-archive, .elementor-location-single'))
    if content is None:
        raise ValueError(f'Missing content region: {path}')
    heading_node = content.find('h1') or (headings[0] if headings else None)
    heading = heading_node.get_text(' ', strip=True) if heading_node else title.split(' - ')[0]
    forms = [form.get('id', '') for form in content.find_all('form')]
    assets = set()
    schema = []
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            schema.append(json.loads(script.string or ''))
        except ValueError:
            continue
    for node in reversed(content.select('script, style, link, svg, object, embed, noscript, template, .gform_wrapper, form')):
        node.decompose()
    for comment in content.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()
    for link in content.select('a.elementor-gallery-item[href]'):
        if link.find('img') is None:
            image = soup.new_tag('img', src=link['href'], alt=link.get('aria-label') or link.get('title') or 'Bag’Em charter photo')
            link.clear()
            link.append(image)
    for node in list(content.find_all(True)):
        if node.parent is None:
            continue
        if node.name not in ALLOWED:
            node.unwrap()
            continue
        previous = node.attrs
        kept = {key: previous[key] for key in ('id', 'alt', 'title', 'datetime', 'colspan', 'rowspan') if key in previous}
        for attr in ('src', 'href', 'poster'):
            raw_value = previous.get(attr)
            if attr == 'src' and node.name == 'img':
                raw_value = previous.get('data-src') or previous.get('data-lazy-src') or raw_value
            converted = public_url(source, raw_value, assets)
            if converted:
                kept[attr] = converted
        if node.name == 'img':
            if 'src' not in kept:
                node.decompose()
                continue
            kept.update(loading='lazy', decoding='async')
            kept.setdefault('alt', '')
            for dimension in ('width', 'height'):
                if str(previous.get(dimension, '')).isdigit():
                    kept[dimension] = previous[dimension]
        if node.name == 'iframe':
            if urlsplit(kept.get('src', '')).hostname not in PLAYER_HOSTS:
                node.decompose()
                continue
            kept.update(loading='lazy', allowfullscreen='', title=kept.get('title') or 'Embedded video or booking tool')
        if node.name == 'video':
            kept.update(controls='', preload='metadata')
        if node.name == 'div' and {'e-gallery-container', 'elementor-gallery__container'}.intersection(previous.get('class', [])):
            kept['class'] = 'gallery-grid'
        if node.name == 'h1':
            if node.get_text(' ', strip=True) == heading:
                if 'id' in kept:
                    node.name = 'span'
                    node.clear()
                else:
                    node.decompose()
                    continue
            else:
                node.name = 'h2'
        node.attrs = kept
    clean = content.decode_contents().strip()
    text_length = len(content.get_text(' ', strip=True))
    if text_length < 30 and not content.find(['img', 'iframe', 'video']):
        raise ValueError(f'Empty migrated content: {path}')
    if forms:
        clean += '<section class="contact-options"><h2>Contact Bag’Em Fishing Charters</h2><p><a href="tel:4079777650">Call (407) 977-7650</a> or <a href="mailto:bagemfishing@gmail.com">email Capt. Bucky</a>.</p></section>'
    og_image = public_url(source, metadata(soup, 'og:image'), assets)
    return dict(path=path, title=title, heading=heading, description=metadata(soup, 'description'),
                image=og_image, image_alt=metadata(soup, 'og:image:alt'), published=metadata(soup, 'article:published_time') or
                next((node.get('datePublished', '') for graph in schema if isinstance(graph, dict) for node in graph.get('@graph', [graph]) if isinstance(node, dict) and node.get('datePublished')), ''),
                modified=metadata(soup, 'article:modified_time'), robots=metadata(soup, 'robots'),
                canonical=(soup.select_one('link[rel=canonical]') or {}).get('href', source),
                schema=schema, assets=assets, forms=forms, content=clean, archive_links=archive_links)


def publication_time(record):
    value = datetime.fromisoformat(record['published'].replace('Z', '+00:00'))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def post_card(record):
    date = publication_time(record)
    date_label = f'{date:%B} {date.day}, {date.year}'
    escaped_path = html.escape(record['path'])
    escaped_title = html.escape(record['heading'])
    image = record['image']
    if not image:
        photo = BeautifulSoup(record['content'], 'html.parser').select_one('img[src]')
        image = photo['src'] if photo else None
    thumbnail = f'<img src="{html.escape(image)}" alt="" loading="lazy" decoding="async">' if image else ''
    description = html.escape(record['description'])
    teaser = f'<p>{description}</p>' if description else ''
    return (f'<li class="post-card"><a href="{escaped_path}">{thumbnail}'
            f'<div class="post-card-copy"><time datetime="{date.date()}">{date_label}</time>'
            f'<h2>{escaped_title}</h2>{teaser}</div></a></li>')


POSTS_PER_PAGE = 12


def blog_page_path(page):
    return '/blog/' if page == 1 else f'/blog/page/{page}/'


def blog_page_links(page, page_count):
    if page_count < 2:
        return ''
    numbers = ''.join(
        f'<li><span aria-current="page">{number}</span></li>' if number == page else
        f'<li><a href="{blog_page_path(number)}" aria-label="Page {number}">{number}</a></li>'
        for number in range(1, page_count + 1)
    )
    previous = f'<a rel="prev" href="{blog_page_path(page - 1)}">Previous posts</a>' if page > 1 else ''
    next_link = (
        f'<a class="blog-pagination-next" rel="next" href="{blog_page_path(page + 1)}">See more posts <span aria-hidden="true">→</span></a>'
        if page < page_count else ''
    )
    return (f'<nav class="blog-pagination" aria-label="Blog pages"><ol>{numbers}</ol>'
            f'<div class="blog-pagination-directions">{previous}{next_link}</div></nav>')


def write_blog_pages(template, posts):
    pages = []
    page_count = max(1, (len(posts) + POSTS_PER_PAGE - 1) // POSTS_PER_PAGE)
    for page in range(1, page_count + 1):
        start = (page - 1) * POSTS_PER_PAGE
        entries = posts[start:start + POSTS_PER_PAGE]
        path = blog_page_path(page)
        grid = '<ol class="post-grid" aria-label="Fishing reports, newest first">' + ''.join(post_card(item) for item in entries) + '</ol>'
        record = dict(template, path=path, nav_path='/blog/', canonical=ORIGIN + path, published='',
                      content='<p class="post-intro">Fishing reports and articles from Capt. Bucky, newest first.</p>'
                              + grid + blog_page_links(page, page_count))
        if page > 1:
            record.update(title=f'{template["title"]} | Page {page}', schema=[])
        target = route_file(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render(record), encoding='utf-8')
        pages.append({'path': path, 'posts': [item['path'] for item in entries]})
    return pages


def render(record):
    escape = html.escape
    path = record['path']
    nav = ''.join(f'<a href="{href}"' + (' aria-current="page"' if href == record.get('nav_path', path) else '') + f'>{label}</a>' for label, href in NAV)
    head = [f'<link rel="canonical" href="{escape(record["canonical"])}">']
    for key, value in [('description', record['description']), ('robots', record['robots'])]:
        if value:
            head.append(f'<meta name="{key}" content="{escape(value)}">')
    for key, value in [('og:title', record['title']), ('og:description', record['description']),
                       ('og:image', urljoin(ORIGIN, record['image']) if record['image'] else ''),
                       ('article:published_time', record['published']), ('article:modified_time', record['modified'])]:
        if value:
            head.append(f'<meta property="{key}" content="{escape(value)}">')
    head.extend('<script type="application/ld+json">' + json.dumps(data, ensure_ascii=False).replace('<', '\\u003c') + '</script>' for data in record['schema'])
    date = record['published'][:10]
    byline = f'<p class="byline"><time datetime="{escape(date)}">{escape(date)}</time></p>' if date else ''
    title = escape(record['title'])
    heading = escape(record['heading'])
    return f'''<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
{''.join(head)}
<link rel="stylesheet" href="/interior.css">
</head><body>
<header><div class="top"><div class="wrap"><a href="tel:4079777650">(407) 977-7650</a><a href="mailto:bagemfishing@gmail.com">bagemfishing@gmail.com</a>{SOCIAL_LINKS}</div></div>
<nav class="wrap" aria-label="Main navigation"><a href="/"><img width="96" height="96" src="/images/bagem-fishing-charters-logo.webp" alt="Bag’Em Fishing Charters home"></a>{nav}<a class="cta" href="/book/">Book it</a></nav></header>
<main id="content"><div class="heading"><div class="wrap"><h1>{heading}</h1>{byline}</div></div>
<article class="content">{record['content']}</article></main>
<footer><div class="wrap"><strong>Bag’Em Fishing Charters</strong> · Tampa Bay, Florida<br><a href="tel:4079777650">(407) 977-7650</a> · <a href="/book/">Book online</a></div></footer>
</body></html>'''


def fetch_asset(path):
    target = ROOT / relative_file(path)
    if target.is_file():
        return
    dirname, _, name = unquote(path).rpartition('/')
    stem, extension = name.rsplit('.', 1)
    candidates = [stem]
    current = stem
    while IMAGE_SIZE.search(current):
        current = IMAGE_SIZE.sub('', current)
        candidates.append(current)
    if len(candidates) > 1 and re.search(r'-[0-9]+$', current):
        candidates.append(re.sub(r'-[0-9]+$', '', current))
    for candidate in candidates:
        try:
            url = ORIGIN + quote(f'{dirname}/{candidate}.{extension}', safe='/')
            data, _, media_type = fetch(url, 24_000_000)
            break
        except HTTPError as error:
            if error.code != 404 or candidate == candidates[-1]:
                raise
    if not (media_type.startswith(('image/', 'video/')) or media_type == 'application/pdf') or media_type == 'image/svg+xml':
        raise ValueError(f'Invalid media type for {path}: {media_type}')
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def write_sitemap(filename, entries):
    namespace = 'http://www.sitemaps.org/schemas/sitemap/0.9'
    ET.register_namespace('', namespace)
    root = ET.Element(f'{{{namespace}}}urlset')
    for path, lastmod in sorted(entries.items()):
        if path in REDIRECTS:
            continue
        node = ET.SubElement(root, f'{{{namespace}}}url')
        ET.SubElement(node, f'{{{namespace}}}loc').text = ORIGIN + path
        if lastmod:
            ET.SubElement(node, f'{{{namespace}}}lastmod').text = lastmod
    ET.ElementTree(root).write(ROOT / filename, encoding='utf-8', xml_declaration=True)


def write_site_metadata(entries, sitemap_parts, legacy_redirects):
    namespace = 'http://www.sitemaps.org/schemas/sitemap/0.9'
    sitemap_index = ET.Element(f'{{{namespace}}}sitemapindex')
    for name, urls in sitemap_parts.items():
        write_sitemap(name, urls)
        child = ET.SubElement(sitemap_index, f'{{{namespace}}}sitemap')
        ET.SubElement(child, f'{{{namespace}}}loc').text = f'{ORIGIN}/{name}'
    ET.ElementTree(sitemap_index).write(ROOT / 'sitemap_index.xml', encoding='utf-8', xml_declaration=True)
    write_sitemap('sitemap.xml', entries)
    (ROOT / 'robots.txt').write_text(f'User-agent: *\nAllow: /\nSitemap: {ORIGIN}/sitemap_index.xml\n', encoding='utf-8')
    config_path = ROOT / 'vercel.json'
    config = json.loads(config_path.read_text(encoding='utf-8'))
    redirects = config.setdefault('redirects', [])
    existing = {item['source']: item for item in redirects}
    for source, destination in sorted((REDIRECTS | legacy_redirects).items()):
        for variant in (source, source.rstrip('/')):
            rule = {'source': variant, 'destination': destination, 'statusCode': 301}
            if variant not in existing:
                redirects.append(rule)
            elif existing[variant] != rule:
                raise ValueError(f'Conflicting rule for {variant}')
    config_path.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
    home_path = ROOT / 'index.html'
    homepage = home_path.read_text(encoding='utf-8')
    if 'rel="canonical"' not in homepage:
        homepage = homepage.replace('</head>', f'<link rel="canonical" href="{ORIGIN}/">\n</head>', 1)
        home_path.write_text(homepage, encoding='utf-8')


def main():
    entries = dict(sitemap(ORIGIN + '/sitemap_index.xml'))
    sitemap_parts = {name: dict(sitemap(f'{ORIGIN}/{name}')) for name in ('page-sitemap.xml', 'post-sitemap.xml')}
    if set(entries) != set().union(*sitemap_parts.values()):
        raise ValueError('The source sitemap index and its page and post sitemaps do not match')
    if len(entries) < 200 or not (HAND_BUILT | REDIRECTS.keys()) <= entries.keys():
        raise RuntimeError(f'Incomplete inventory: {len(entries)} URLs')
    paths = sorted(entries.keys() - HAND_BUILT - REDIRECTS.keys())
    assets = set()
    records = {}
    failures = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as workers:
        pending = {workers.submit(snapshot, path): path for path in paths}
        for future in concurrent.futures.as_completed(pending):
            path = pending[future]
            try:
                item = future.result()
                records[path] = item
                assets.update(item['assets'])
            except Exception as exc:
                failures[path] = str(exc)
    if failures:
        raise RuntimeError(f'Could not migrate {len(failures)} routes: {json.dumps(failures)}')
    indexed_count = len(records)
    checked_archives = set(entries)
    skipped_archives = {}
    linked_redirects = {}
    for _ in range(3):
        archive_paths = set().union(*(item['archive_links'] for item in records.values())) - checked_archives
        if not archive_paths:
            break
        checked_archives.update(archive_paths)
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as workers:
            pending = {workers.submit(snapshot, path): path for path in archive_paths}
            for future in concurrent.futures.as_completed(pending):
                path = pending[future]
                try:
                    item = future.result()
                    records[path] = item
                    assets.update(item['assets'])
                except LegacyRedirect as exc:
                    linked_redirects[path] = exc.destination
                except Exception as exc:
                    skipped_archives[path] = str(exc)
    for source, destination in list(linked_redirects.items()):
        if destination not in records and destination not in HAND_BUILT:
            skipped_archives[source] = f'Redirects to an unavailable destination: {destination}'
            del linked_redirects[source]
    print(f'Parsed {len(records)} source pages and found {len(assets)} local assets.', flush=True)
    missing_media = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as workers:
        pending = {workers.submit(fetch_asset, path): path for path in assets}
        for future in concurrent.futures.as_completed(pending):
            try:
                future.result()
            except Exception as exc:
                missing_media[pending[future]] = str(exc)
    post_paths = set(sitemap_parts['post-sitemap.xml']) - REDIRECTS.keys()
    for path, record in records.items():
        if record['assets'] & missing_media.keys():
            fragment = BeautifulSoup(record['content'], 'html.parser')
            for node in fragment.select('img[src], a[href], source[src]'):
                target_url = node.get('src') or node.get('href')
                if urlsplit(target_url).path in missing_media:
                    if node.name == 'a':
                        node.unwrap()
                    else:
                        node.decompose()
            record['content'] = str(fragment)
            if record['image'] and urlsplit(record['image']).path in missing_media:
                record['image'] = None
        if path in post_paths and record['image']:
            photo_path = urlsplit(record['image']).path
            image_paths = [urlsplit(node['src']).path for node in BeautifulSoup(record['content'], 'html.parser').select('img[src]')]
            def original_path(value):
                photo = Path(value)
                return photo.with_name(IMAGE_SIZE.sub('', photo.stem) + photo.suffix)
            if photo_path and all(original_path(photo_path) != original_path(value) for value in image_paths if value):
                image = html.escape(record['image'])
                alt = html.escape(record['image_alt'])
                record['content'] = f'<figure class="post-featured"><img src="{image}" alt="{alt}" decoding="async"></figure>' + record['content']
    posts = sorted((records[path] for path in post_paths), key=lambda item: (publication_time(item), item['path']), reverse=True)
    blog_pages = write_blog_pages(records['/blog/'], posts)
    paginated_paths = {page['path'] for page in blog_pages}
    for path, record in records.items():
        if path in paginated_paths:
            continue
        target = route_file(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render(record), encoding='utf-8')
    for path in ('/book/', '/rates/'):
        target = route_file(path)
        markup = target.read_text(encoding='utf-8')
        if 'class="social-links"' not in markup:
            top_bar_end = '</a></div></div>\n<nav'
            if top_bar_end not in markup:
                raise ValueError(f'Cannot find header contact bar: {path}')
            markup = markup.replace(top_bar_end, '</a>' + SOCIAL_LINKS + '</div></div>\n<nav', 1)
            target.write_text(markup, encoding='utf-8')
    assert all(route_file(path).is_file() for path in entries.keys() - REDIRECTS.keys())
    write_site_metadata(entries, sitemap_parts, linked_redirects)
    report = dict(source_urls=len(entries), generated=indexed_count, extra_archives=len(records)-indexed_count,
                  skipped_archives=skipped_archives, retained=sorted(HAND_BUILT),
                  redirects=REDIRECTS, linked_archive_redirects=linked_redirects,
                  media_files=len(assets)-len(missing_media), missing_media=missing_media,
                  forms={path: item['forms'] for path, item in sorted(records.items()) if item['forms']},
                  urls=sorted(entries), articles_in_archive=len(posts), blog_pages=blog_pages,
                  ordered_posts=[{'path': item['path'], 'published': item['published'],
                                  'images': len(BeautifulSoup(item['content'], 'html.parser').select('img[src]'))} for item in posts])
    (ROOT / '.github' / 'migration-report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Validated {len(entries)} sitemap routes, including {len(REDIRECTS)} redirect. Missing media: {len(missing_media)}.', flush=True)


if __name__ == '__main__':
    main()
