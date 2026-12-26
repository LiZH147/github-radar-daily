"""每日四栏目调研、中文内容合成与 EdgeOne 发布编排。

完全复用本项目的核心逻辑：config.PRESETS、Radar/scan、db、queries、scorer、exporter。
默认只选刚刚冒出来的新项目：created_at 在近 7 天内（可用 --new-days 调整）。
用法：
  python -X utf8 daily_publish.py collect [--limit-enrich 80] [--per-preset 12] [--new-days 7]
  python -X utf8 daily_publish.py render [--date YYYY-MM-DD] [--zh path/to/content_zh.json]
  python -X utf8 main.py deploy [--date YYYY-MM-DD] [--project github-radar-daily] [--publish-to edgeone|cloudflare|local]
  python -X utf8 main.py daily [--limit-enrich 80] [--per-preset 12] [--publish-to edgeone|cloudflare|local]
"""
import argparse
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
from datetime import date, timedelta

from core import config
from core import db
from core import exporter
from core import github_fetcher
from core import queries
from core.radar import Radar, upsert
from core import scorer

ROOT = Path(__file__).resolve().parent
PUBLISH = ROOT / 'exports' / 'publish'
SITE = ROOT / 'site'
COLUMNS = (
    ('ai_general', '全能 AI 与效率工具', '文档、表格、智能助手与自动化'),
    ('ecommerce', '电商与跨境运营', '选品、商品视觉、评论分析与订单报表'),
    ('creator', '自媒体与知识库', '订阅、写作排版、字幕与知识检索'),
    ('developer', '开发者与 Agent 生态', '编程助手、工具协议、测试与本地推理'),
)
DEFAULT_LIMIT_ENRICH = 80
DEFAULT_PER_PRESET = 12
DEFAULT_MIN_SCORE = 35
DEFAULT_MIN_STARS = 90
DEFAULT_NEW_DAYS = 7
DEFAULT_PROJECT = 'github-radar-daily'
PUBLISH_TARGETS = ('edgeone', 'cloudflare', 'local')
# Core categories per preset = the S/A tracks that define that column's purpose.
CORE_CATEGORIES = {
    'ai_general': {'数据分析与办公自动化', '智能助手与工具', '图像与设计', '搜索与研究'},
    'ecommerce': {'电商跨境', 'AI作图与电商视觉'},
    'creator': {'自媒体与知识库', 'AI视频与内容素材', '写作与排版'},
    'developer': {'开发与测试', '智能助手与工具', '本地部署与成本优化', '搜索与研究'},
}
URL_RE = re.compile(r'https://[A-Za-z0-9.-]+\.(?:edgeone\.(?:app|cool|run|pages\.dev)|pages\.dev)(?:[^\s"\'<>)]*)?')


def load_env():
    """Load project .env into os.environ without overriding existing values."""
    path = ROOT / '.env'
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def day_str():
    return db.day()


def publish_dir(date):
    return PUBLISH / date


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(config.dumps(obj), encoding='utf-8')


def read_json(path, default=None):
    if not Path(path).exists():
        return default
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _published_streak(name, today=None):
    """Consecutive past days this repo already appeared on the published list."""
    today = date.fromisoformat(today or db.day())
    streak = 0
    while True:
        d = (today - timedelta(days=streak + 1)).isoformat()
        data = read_json(PUBLISH / d / 'candidates.json')
        if not data or not any(x.get('full_name') == name for x in data.get('items', [])):
            break
        streak += 1
        if streak >= 14:
            break
    return streak


def _velocity(row):
    """Trust real daily snapshot gains; fall back to average since creation only on cold start."""
    gain = max(row.get('stars_1d') or 0, row.get('snap_delta') or 0)
    if gain > 0:
        return round(gain, 1)
    age = _age_days(row.get('created_at')) or 1
    return round((row.get('stars_total') or 0) / max(1, age), 1)


def _pick_rank(row, core_terms, decay=0.75):
    """Growth-first ranking with a soft penalty for consecutive days on the list."""
    text = ' '.join([row.get('description') or '', row.get('topics_json') or ''])
    velocity = _velocity(row)
    streak = row.get('streak_days') or 0
    adjusted = velocity * max(0.3, decay ** streak)
    return (round(adjusted, 2), scorer.hits(text, core_terms), velocity,
            row.get('stars_total') or 0, -(_age_days(row.get('created_at')) or 999))


def _age_days(created_at, today=None):
    if not created_at:
        return None
    try:
        return (date.fromisoformat(str(created_at)[:10]) - date.fromisoformat(today or db.day())).days * -1
    except ValueError:
        return None


def _fresh(row, today):
    reasons = []
    age = _age_days(row.get('created_at'), today)
    if age is not None:
        reasons.append('今日新建' if age <= 0 else f'{age} 天前新建')
    gain = row.get('stars_velocity') or row.get('stars_1d') or 0
    if gain > 0:
        reasons.append(f'今日 +{gain} Star')
    if str(row.get('pushed_at') or '')[:10] == today:
        reasons.append('今日提交')
    if str(row.get('latest_release_at') or '')[:10] == today:
        reasons.append('新版本')
    if row.get('trending_rank'):
        reasons.append('GitHub 榜位 #%s' % row['trending_rank'])
    if row.get('streak_days'):
        reasons.append(f'连续上榜 {row["streak_days"]} 天')
    return reasons


def _compact(row, columns, today):
    keys = ('full_name', 'display_name', 'html_url', 'description', 'language',
            'created_at', 'stars_total', 'stars_1d', 'stars_7d', 'forks', 'open_issues',
            'size', 'homepage', 'license_spdx', 'score_total',
            'deploy_tier', 'deploy_reason', 'one_liner_zh', 'target_audience',
            'input_output', 'caveats', 'test_material_hint', 'latest_release_tag',
            'pushed_at', 'latest_release_at', 'source_summary', 'reasons',
            'tracks', 'breakdown', 'readme_excerpt', 'status')
    item = {k: row.get(k) for k in keys}
    item['deploy_label'] = scorer.TIERS.get(row.get('deploy_tier'), '待核对')
    item['primary_category'] = row.get('primary_category')
    item['columns'] = list(columns)
    item['age_days'] = _age_days(row.get('created_at'), today)
    item['stars_velocity'] = _velocity(row)
    item['streak_days'] = row.get('streak_days') or 0
    item['fresh_reasons'] = _fresh(row, today)
    item['readme_excerpt'] = (row.get('readme_excerpt') or '')[:600]
    return item


# Cloned/SEO-farmed repos that piggyback on well-known product names to farm stars.
SPAM_REPO_NAMES = (
    'milvus', 'qdrant', 'turbopuffer', 'browser-use', 'semantic-kernel',
    'multi-on', 'runpod-cli', 'llm-cli-simonw', 'claude-code-skills',
    'prometheus-prompts', 'refact-ai', 'fabfilter', 'waves-', 'cherry-audio',
    'softube', 'u-he-', 'eventide-', 'exponential-audio', 'gta6', 'vodka',
    'prompthub-ai', 'axolotl',
)
# Bulk-generated SEO descriptions: "For <role>, <product> is the ..." / "<product>; <pitch>"
SPAM_DESC_RE = re.compile(
    r'^(?:For [^,]{3,70}, [A-Z][\w\s.\-]{2,60} is the |'
    r'[A-Z][\w\s.\-]{2,60}; (?:a |an |the |command|digital|structured|vocal|dynamics|audio))',
    re.I)
SPAM_ROLE_RE = re.compile(
    r'Windows (?:plugin|desktop|app)|mixing (?:and mastering )?engineers|'
    r'synthesizer players|post-production sound mixers|modular synth newcomers|'
    r'synth and DAW users|developers who script against LLM APIs', re.I)


def _is_spam(row):
    name = (row.get('full_name') or '').lower().split('/')[-1]
    desc = (row.get('description') or '').strip()
    forks = row.get('forks') or 0
    issues = row.get('open_issues') or 0
    size = row.get('size') or 0
    homepage = (row.get('homepage') or '').lower()
    # Bulk star-farming networks: 0 forks, 0 issues, ~1 MB template repo,
    # often paired with an auto-generated <owner>.github.io/<repo>/ landing page.
    if forks == 0 and issues == 0 and size <= 2000:
        return True
    if '.github.io/' in homepage and forks <= 1 and issues == 0:
        return True
    if any(bad in name for bad in SPAM_REPO_NAMES):
        return True
    if SPAM_DESC_RE.search(desc) or SPAM_ROLE_RE.search(desc):
        return True
    return False


def _pick_column(rows, preset_key, per_preset, min_score, used=None,
                 new_days=DEFAULT_NEW_DAYS, min_stars=DEFAULT_MIN_STARS):
    """Rising stars only: created within new_days, >= min_stars, column-relevant, non-spam."""
    used = used or set()
    groups = config.PRESETS[preset_key]['keyword_groups']
    names = set(groups)
    core = CORE_CATEGORIES.get(preset_key, set())
    core_terms = [t for g, gg in groups.items() if g in core for t in gg['keywords']]
    all_terms = [t for gg in groups.values() for t in gg['keywords']]

    def eligible(r, age_limit):
        age = _age_days(r.get('created_at'))
        if r['full_name'] in used or age is None or not (0 <= age <= age_limit):
            return False
        if (r.get('stars_total') or 0) < min_stars or _is_spam(r):
            return False
        return bool((r.get('description') or '').strip() or (r.get('topics_json') or '').strip())

    # Only widen the creation window when the strict one cannot fill the column;
    # the >= min_stars floor and anti-spam filter never relax.
    found = []
    for age_limit in dict.fromkeys((new_days, min(new_days * 2, 30))):
        found = []
        seen = set(used)
        for r in rows:
            if r['full_name'] in seen or not eligible(r, age_limit):
                continue
            text = ' '.join([r.get('description') or '', r.get('topics_json') or ''])
            if r['primary_category'] in core or scorer.hits(text, core_terms):
                found.append(r)
                seen.add(r['full_name'])
        if len(found) >= per_preset:
            break
    return sorted(found, key=lambda r: _pick_rank(r, core_terms), reverse=True)[:per_preset]


def scan_newstars(new_days=DEFAULT_NEW_DAYS, min_stars=DEFAULT_MIN_STARS, cfg=None):
    """Use GitHub Search to pull recently created repos that already have traction."""
    cfg = cfg or config.load(ROOT)
    created_after = (date.today() - timedelta(days=new_days)).isoformat()
    gh = github_fetcher.GitHub(config.token(cfg))
    patches = {}
    for key, _, _ in COLUMNS:
        groups = config.PRESETS[key]['keyword_groups']
        core = CORE_CATEGORIES.get(key, set())
        terms = [t for g, gg in groups.items() if g in core for t in gg['keywords']]
        for p in gh.search_newstars(terms, created_after, min_stars, limit=100):
            patches[p['full_name']] = p
    for p in gh.search_newstars([], created_after, min_stars, limit=100, pages=6):
        patches[p['full_name']] = p
    with db.session(ROOT, True) as c:
        for name, patch in patches.items():
            upsert(c, name, cfg, patch, ['NEW-STAR'])
    return dict(mode='newstars', status='success' if patches else 'partial',
                repos_updated=len(patches), created_after=created_after,
                min_stars=min_stars, warnings=gh.warnings[:10])


def collect(limit_enrich=DEFAULT_LIMIT_ENRICH, per_preset=DEFAULT_PER_PRESET,
            min_score=DEFAULT_MIN_SCORE, no_scan=False, new_days=DEFAULT_NEW_DAYS,
            min_stars=DEFAULT_MIN_STARS):
    """Pull rising stars (created recently, >= min_stars) and split into four columns."""
    load_env()
    today = day_str()
    out = publish_dir(today)
    runs, by_column, used = [], {}, set()
    run = ({'mode': 'newstars', 'status': 'skipped', 'repos_updated': 0}
           if no_scan else scan_newstars(new_days, min_stars))
    runs.append(dict(preset='rising_stars', column='新星搜索', **run))
    with db.session(ROOT) as c:
        rows = queries.select(c, 'ranked', limit=-1, export=True)['items']
        extra = {r['full_name']: r for r in db.rows(
            c, 'SELECT full_name, created_at, forks, open_issues, size, homepage FROM repos')}
        snaps = {}
        for s in db.rows(c, 'SELECT repo_full_name, snap_date, stars_total FROM daily_snapshots '
                            'ORDER BY snap_date DESC'):
            snaps.setdefault(s['repo_full_name'], []).append(s)
    for r in rows:
        r.update(extra.get(r['full_name']) or {})
        history = snaps.get(r['full_name']) or []
        if len(history) >= 2:
            span = max(1, (date.fromisoformat(history[0]['snap_date'])
                           - date.fromisoformat(history[1]['snap_date'])).days)
            r['snap_delta'] = max(0, (history[0]['stars_total'] or 0)
                                  - (history[1]['stars_total'] or 0)) / span
        r['streak_days'] = _published_streak(r['full_name'], today)
    for key, title, desc in COLUMNS:
        picked = _pick_column(rows, key, per_preset, min_score, used, new_days, min_stars)
        used.update(r['full_name'] for r in picked)
        by_column[key] = [_compact(r, [title], today) for r in picked]
        write_json(out / 'columns' / f'{key}.json',
                   dict(preset=key, column=title, description=desc, date=today,
                        scan=run, items=by_column[key]))

    merged = {}
    for key, title, _ in COLUMNS:
        for item in by_column.get(key, []):
            name = item['full_name']
            if name in merged:
                merged[name]['columns'] = list(dict.fromkeys(merged[name]['columns'] + [title]))
            else:
                merged[name] = item
    candidates = dict(date=today, generated_at=db.now(), columns=[
        dict(key=k, title=t, description=d, count=len(by_column.get(k, [])))
        for k, t, d in COLUMNS], runs=runs, items=list(merged.values()))
    write_json(out / 'candidates.json', candidates)
    write_json(out / 'collect_result.json', dict(
        date=today, total=len(merged), new_days=new_days, min_stars=min_stars,
        per_column={k: len(v) for k, v in by_column.items()},
        runs=runs, candidates=str((out / 'candidates.json').resolve())))
    return candidates


def _zh_fallback(item):
    """Deterministic Chinese fallback when AI-polished copy is unavailable."""
    desc = (item.get('description') or '').strip()
    name = item.get('display_name') or item['full_name']
    tagline = item.get('one_liner_zh') or desc or '用途待核对，请查看原始说明'
    if not re.search('[一-龥]', tagline):
        tagline = f'{name}：{desc[:120]}' if desc else f'{name}：用途待核对'
    parts = []
    if desc:
        parts.append(f'原始说明：{desc[:300]}')
    if item.get('target_audience'):
        parts.append(f'适用人群：{item["target_audience"]}')
    if item.get('input_output'):
        parts.append(f'核心场景：{item["input_output"]}')
    parts.append(f'部署门槛：{item.get("deploy_label")}，{item.get("deploy_reason") or "待核对"}')
    if item.get('caveats'):
        parts.append(f'边界提示：{item["caveats"]}')
    if item.get('latest_release_tag'):
        parts.append(f'最新版本：{item["latest_release_tag"]}')
    return dict(
        title_zh=name,
        tagline_zh=tagline,
        summary_zh='；'.join(parts),
        highlights_zh='；'.join(item.get('fresh_reasons') or [item.get('source_summary') or 'GitHub 公开项目']),
        translation_status='auto',
    )


def _merge_zh(data, zh_path=None):
    """Attach AI-polished Chinese copy (or deterministic fallback) to every candidate."""
    day_dir = publish_dir(data['date'])
    zh = read_json(zh_path) if zh_path else read_json(day_dir / 'content_zh.json')
    if isinstance(zh, list):
        zh = {r['full_name']: r for r in zh if isinstance(r, dict) and r.get('full_name')}
    zh = zh or {}
    for item in data['items']:
        copy = zh.get(item['full_name']) or {}
        fallback = _zh_fallback(item)
        item['content_zh'] = {
            'title_zh': copy.get('title_zh') or fallback['title_zh'],
            'tagline_zh': copy.get('tagline_zh') or fallback['tagline_zh'],
            'summary_zh': copy.get('summary_zh') or fallback['summary_zh'],
            'highlights_zh': copy.get('highlights_zh') or fallback['highlights_zh'],
            'translation_status': copy.get('translation_status', 'ai' if copy else 'auto'),
        }
    return data


def _archive(current):
    """Collect every published day into site/archive/<date>.json + index.json."""
    days = {}
    for p in sorted(PUBLISH.glob('????-??-??/candidates.json')):
        day = p.parent.name
        if day == current['date']:
            days[day] = current
            continue
        data = read_json(p)
        if isinstance(data, dict) and isinstance(data.get('items'), list):
            days[day] = _merge_zh(data)
    arch = SITE / 'archive'
    arch.mkdir(parents=True, exist_ok=True)
    index = []
    for day in sorted(days, reverse=True):
        data = days[day]
        (arch / f'{day}.json').write_text(
            json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        index.append(dict(date=day, total=len(data['items']),
                          columns=[dict(key=c['key'], title=c['title'], count=c['count'])
                                   for c in data.get('columns', [])]))
    (arch / 'index.json').write_text(
        json.dumps(dict(days=index), ensure_ascii=False, indent=2), encoding='utf-8')
    return days, index


def render(date=None, zh_path=None):
    today = date or day_str()
    out = publish_dir(today)
    data = read_json(out / 'candidates.json')
    if data is None:
        raise SystemExit(f'缺少候选数据：{out / "candidates.json"}，请先运行 collect')
    _merge_zh(data, zh_path)
    SITE.mkdir(parents=True, exist_ok=True)
    days, index = _archive(data)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    (SITE / 'data.json').write_text(payload, encoding='utf-8')
    (SITE / 'styles.css').write_text(STYLES, encoding='utf-8')
    (SITE / 'app.js').write_text(APP_JS, encoding='utf-8')
    # Inline latest day + full archive so file:// can switch dates without fetch.
    inline = json.dumps(dict(dates=[d['date'] for d in index], data=days),
                        ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    html = (INDEX_HTML.replace('__DATE__', today)
            .replace('__ARCHIVE__', inline)
            .replace('__DATA__', payload.replace('</', '<\\/')))
    (SITE / 'index.html').write_text(html, encoding='utf-8')
    write_json(out / 'render_result.json', dict(date=today, site=str(SITE.resolve()),
               items=len(data['items']), archive_days=[d['date'] for d in index],
               ai_polished=sum(
                   1 for i in data['items'] if i['content_zh']['translation_status'] == 'ai')))
    return data


def _edgeone_bin():
    found = shutil.which('edgeone')
    if found:
        return found
    for candidate in (r'C:\Program Files\nodejs\edgeone', r'C:\Program Files\nodejs\edgeone.cmd'):
        if Path(candidate).exists():
            return candidate
    raise SystemExit('未找到 edgeone CLI')


def _cloudflare_cmd():
    found = shutil.which('wrangler')
    if found:
        return [found]
    npx = shutil.which('npx')
    if npx:
        return [npx, '--yes', 'wrangler']
    raise SystemExit('未找到 wrangler 或 npx；请安装 Node.js，或运行 npx wrangler login')


def _open_in_browser(path):
    try:
        if sys.platform == 'win32':
            os.startfile(str(path))
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', str(path)])
        else:
            subprocess.Popen(['xdg-open', str(path)])
        return True
    except Exception:
        return False


def _serve_local(today, project, open_local=True, port=8765):
    import http.server

    class _Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(SITE.resolve()), **kwargs)

        def log_message(self, *args):
            pass

    for attempt in range(20):
        try:
            httpd = http.server.ThreadingHTTPServer(('127.0.0.1', port + attempt), _Quiet)
            break
        except OSError:
            continue
    else:
        raise SystemExit('本地端口均被占用：%d-%d' % (port, port + 19))
    url = 'http://127.0.0.1:%d/index.html' % httpd.server_address[1]
    result = dict(date=today, target='local', project=project, returncode=0,
                  url=url, urls=[url], served=True,
                  opened=bool(open_local and _open_in_browser(url)))
    write_json(publish_dir(today) / 'deploy_result.json', result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return result


def _deploy_local(today, project, open_local=True, serve=False, port=8765):
    if serve:
        return _serve_local(today, project, open_local, port)
    path = (SITE / 'index.html').resolve()
    url = path.as_uri()
    result = dict(date=today, target='local', project=project, returncode=0,
                  url=url, urls=[url], opened=bool(open_local and _open_in_browser(path)))
    write_json(publish_dir(today) / 'deploy_result.json', result)
    return result


def _deploy_edgeone(today, project):
    cmd = [_edgeone_bin(), 'pages', 'deploy', str(SITE.resolve()), '-n', project, '-e', 'production']
    token = os.getenv('EDGEONE_API_TOKEN', '').strip()
    if token:
        cmd += ['-t', token]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
    output = (proc.stdout or '') + '\n' + (proc.stderr or '')
    urls = list(dict.fromkeys(URL_RE.findall(output)))
    result = dict(date=today, target='edgeone', project=project, returncode=proc.returncode,
                  urls=urls, url=urls[0] if urls else '',
                  output=output[-3000:].replace(token, '[已隐藏]') if token else output[-3000:])
    write_json(publish_dir(today) / 'deploy_result.json', result)
    if proc.returncode != 0:
        raise SystemExit('EdgeOne 部署失败：\n' + result['output'])
    return result


def _deploy_cloudflare(today, project):
    token = os.getenv('CLOUDFLARE_API_TOKEN', '').strip()
    account = os.getenv('CLOUDFLARE_ACCOUNT_ID', '').strip()
    if not token and not account:
        raise SystemExit('未检测到 Cloudflare 凭据：请在 .env 设置 CLOUDFLARE_API_TOKEN 与 '
                         'CLOUDFLARE_ACCOUNT_ID，或先运行 npx wrangler login')
    cmd = _cloudflare_cmd() + ['pages', 'deploy', str(SITE.resolve()),
                               '--project-name', project, '--branch', 'main']
    env = os.environ.copy()
    env['CI'] = '1'
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                          errors='replace', env=env)
    output = (proc.stdout or '') + '\n' + (proc.stderr or '')
    urls = list(dict.fromkeys(URL_RE.findall(output)))
    result = dict(date=today, target='cloudflare', project=project, returncode=proc.returncode,
                  urls=urls, url=urls[0] if urls else '',
                  output=output[-3000:].replace(token, '[已隐藏]') if token else output[-3000:])
    write_json(publish_dir(today) / 'deploy_result.json', result)
    if proc.returncode != 0:
        raise SystemExit('Cloudflare 部署失败：\n' + result['output'])
    return result


def deploy(date=None, project=DEFAULT_PROJECT, target='edgeone', open_local=True,
           serve=False, port=8765):
    load_env()
    today = date or day_str()
    if not (SITE / 'index.html').exists():
        raise SystemExit('站点未生成，请先运行 render')
    if target == 'local':
        return _deploy_local(today, project, open_local, serve, port)
    if target == 'cloudflare':
        return _deploy_cloudflare(today, project)
    if target == 'edgeone':
        return _deploy_edgeone(today, project)
    raise SystemExit('未知发布目标：%s（可选 edgeone / cloudflare / local）' % target)


def main():
    p = argparse.ArgumentParser(description='开源雷达每日四栏目调研与发布（EdgeOne / Cloudflare / 本地）')
    sub = p.add_subparsers(dest='action', required=True)
    c = sub.add_parser('collect')
    c.add_argument('--limit-enrich', type=int, default=DEFAULT_LIMIT_ENRICH)
    c.add_argument('--per-preset', type=int, default=DEFAULT_PER_PRESET)
    c.add_argument('--min-score', type=int, default=DEFAULT_MIN_SCORE)
    c.add_argument('--min-stars', type=int, default=DEFAULT_MIN_STARS)
    c.add_argument('--new-days', type=int, default=DEFAULT_NEW_DAYS)
    c.add_argument('--no-scan', action='store_true')
    r = sub.add_parser('render')
    r.add_argument('--date', default=None)
    r.add_argument('--zh', default=None)
    d = sub.add_parser('deploy')
    d.add_argument('--date', default=None)
    d.add_argument('--project', default=DEFAULT_PROJECT)
    d.add_argument('--publish-to', choices=PUBLISH_TARGETS, default='edgeone')
    d.add_argument('--no-open', action='store_true', help='local 模式只生成，不自动打开浏览器')
    d.add_argument('--serve', action='store_true', help='local 模式启动 http://127.0.0.1 本地服务并打开')
    d.add_argument('--port', type=int, default=8765)
    full = sub.add_parser('daily')
    full.add_argument('--limit-enrich', type=int, default=DEFAULT_LIMIT_ENRICH)
    full.add_argument('--per-preset', type=int, default=DEFAULT_PER_PRESET)
    full.add_argument('--min-score', type=int, default=DEFAULT_MIN_SCORE)
    full.add_argument('--min-stars', type=int, default=DEFAULT_MIN_STARS)
    full.add_argument('--new-days', type=int, default=DEFAULT_NEW_DAYS)
    full.add_argument('--no-scan', action='store_true')
    full.add_argument('--no-deploy', action='store_true', help='等价于 --publish-to local --no-open')
    full.add_argument('--publish-to', choices=PUBLISH_TARGETS, default='edgeone')
    full.add_argument('--no-open', action='store_true')
    full.add_argument('--zh', default=None)
    full.add_argument('--project', default=DEFAULT_PROJECT)
    args = p.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if stream:
            stream.reconfigure(encoding='utf-8')
    if args.action == 'collect':
        res = collect(args.limit_enrich, args.per_preset, args.min_score,
                      args.no_scan, args.new_days, args.min_stars)
        print(json.dumps(res['runs'], ensure_ascii=False, indent=2))
    elif args.action == 'render':
        res = render(args.date, args.zh)
        print(json.dumps({'date': res['date'], 'items': len(res['items'])}, ensure_ascii=False))
    elif args.action == 'deploy':
        res = deploy(args.date, args.project, args.publish_to, not args.no_open,
                     args.serve, args.port)
        print(json.dumps({'target': res['target'], 'project': res['project'],
                          'urls': res['urls']}, ensure_ascii=False))
    else:
        target = 'local' if args.no_deploy else args.publish_to
        open_local = not (args.no_deploy or args.no_open)
        res = collect(args.limit_enrich, args.per_preset, args.min_score,
                      args.no_scan, args.new_days, args.min_stars)
        render(res['date'], args.zh)
        print(json.dumps({'date': res['date'], 'items': len(res['items']),
                          'new_days': args.new_days, 'min_stars': args.min_stars,
                          'per_column': {c['key']: c['count'] for c in res['columns']}},
                         ensure_ascii=False))
        dep = deploy(res['date'], args.project, target, open_local)
        print(json.dumps({'publish_to': target, 'deploy_urls': dep['urls']},
                         ensure_ascii=False))


INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GitHub 开源雷达 · __DATE__</title>
<link rel="stylesheet" href="styles.css">
</head>
<body>
<a class="gh-badge" href="https://github.com/liangdabiao/github-radar-daily" target="_blank" rel="noopener noreferrer" title="查看本项目 GitHub 仓库">
  <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path fill="currentColor" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82a7.65 7.65 0 0 1 2-.27c.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"/></svg>
  <span>GitHub 项目</span>
</a>
<header class="hero">
  <div class="wrap">
    <div class="eyebrow">OPEN SOURCE RADAR · DAILY</div>
    <h1>GitHub 开源项目雷达</h1>
    <p class="sub">四大栏目每日调研 · 只收录近 7 天新建且 ≥90 Star 的冒头新星 · 按日增 Star 排序防霸榜 · 中文翻译、核心表达与简介分析</p>
    <div class="meta"><span id="dateText">__DATE__</span><span id="countText"></span><span id="scanText"></span></div>
  </div>
</header>
<main class="wrap">
  <nav class="tabs" id="tabs"></nav>
  <div class="toolbar">
    <select id="daySel" title="选择查看日期" aria-label="选择查看日期"></select>
    <input id="q" type="search" placeholder="搜索项目名、中文简介、核心表达或关键词…">
    <select id="sort">
      <option value="velocity">按日增 Star（默认）</option>
      <option value="created">按最新创建</option>
      <option value="score">按综合分</option>
      <option value="stars_1d">按今日 Star 增长</option>
      <option value="stars_total">按总 Star</option>
    </select>
  </div>
  <section id="grid" class="grid"></section>
  <footer>数据来源：GitHub Trending / Search API / 关注作者 · 评分来自本地 9 维证据模型，非实测结论 · 每日自动更新</footer>
</main>
<script id="radar-data" type="application/json">__DATA__</script>
<script id="radar-archive" type="application/json">__ARCHIVE__</script>
<script src="app.js"></script>
</body>
</html>
"""

STYLES = """:root{--bg:#f6f8fb;--card:#fff;--ink:#111827;--muted:#5b6472;--line:#e5e9f0;--accent:#1d4ed8;--soft:#eef4ff;--warn:#b45309;--ok:#047857}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1220px;margin:0 auto;padding:0 24px}
.hero{background:linear-gradient(135deg,#0f172a,#1e3a8a);color:#fff;padding:44px 0 38px}
.gh-badge{position:fixed;top:16px;right:max(24px,calc((100% - 1220px)/2 + 24px));z-index:100;display:inline-flex;align-items:center;gap:8px;padding:8px 14px;border-radius:999px;background:rgba(15,23,42,.72);border:1px solid rgba(255,255,255,.24);color:#fff;font-size:13px;font-weight:600;text-decoration:none;backdrop-filter:blur(8px);box-shadow:0 4px 16px rgba(15,23,42,.2)}
.gh-badge:hover{background:rgba(15,23,42,.92);border-color:#93c5fd;color:#bfdbfe}
.eyebrow{font-size:12px;letter-spacing:.18em;color:#93c5fd;font-weight:700}
h1{margin:8px 0 6px;font-size:34px;letter-spacing:-.02em}.sub{margin:0;color:#cbd5e1}
.meta{display:flex;gap:12px;flex-wrap:wrap;margin-top:18px}.meta span{background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.18);border-radius:999px;padding:4px 12px;font-size:12px}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin:26px 0 16px}
.tab{border:1px solid var(--line);background:var(--card);color:var(--muted);padding:9px 16px;border-radius:10px;cursor:pointer;font-weight:600;font-size:14px}
.tab.active{background:var(--accent);border-color:var(--accent);color:#fff}
.toolbar{display:flex;gap:10px;margin-bottom:18px}
#q{flex:1;padding:11px 14px;border:1px solid var(--line);border-radius:10px;background:var(--card);font-size:14px}
#sort{padding:11px;border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--ink)}
#daySel{padding:11px 10px;border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--ink);font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(560px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px 22px;box-shadow:0 1px 2px rgba(15,23,42,.04)}
.card-top{display:flex;justify-content:space-between;gap:12px;align-items:flex-start}
.card h2{margin:0 0 4px;font-size:19px;line-height:1.35}
.slug{color:var(--muted);font-size:12px;word-break:break-all}
.score{white-space:nowrap;background:var(--soft);color:var(--accent);font-weight:800;font-size:18px;padding:4px 10px;border-radius:8px}
.tagline{margin:12px 0 8px;font-weight:600;color:#0f172a}
.summary{margin:0;color:#374151;font-size:14px}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin:12px 0}
.chip{background:#f1f5f9;border:1px solid var(--line);border-radius:6px;padding:2px 8px;font-size:12px;color:#334155}
.chip.fresh{background:#ecfdf5;border-color:#a7f3d0;color:var(--ok)}
.chip.warn{background:#fffbeb;border-color:#fde68a;color:var(--warn)}
.details{margin-top:10px;border-top:1px dashed var(--line);padding-top:10px;font-size:13px;color:var(--muted)}
.details b{color:#334155}
.links{margin-top:12px;display:flex;gap:14px;align-items:center;font-size:13px}
.links a{color:var(--accent);text-decoration:none;font-weight:600}.links a:hover{text-decoration:underline}
footer{margin:36px 0 50px;color:var(--muted);font-size:12px;border-top:1px solid var(--line);padding-top:16px}
@media(max-width:640px){.grid{grid-template-columns:1fr}h1{font-size:26px}.wrap{padding:0 14px}}
"""

APP_JS = r"""const __inline=document.getElementById('radar-data');
const __archiveEl=document.getElementById('radar-archive');
let __archive=null;
try{__archive=__archiveEl?JSON.parse(__archiveEl.textContent):null;}catch(e){}
const __boot=__inline?Promise.resolve(JSON.parse(__inline.textContent)):fetch('data.json').then(r=>r.json());
__boot.then(latest=>{
  const cache={};
  if(__archive&&__archive.data){for(const k in __archive.data)cache[k]=__archive.data[k];}
  cache[latest.date]=cache[latest.date]||latest;
  let dates=(__archive&&__archive.dates&&__archive.dates.length)?__archive.dates.slice():Object.keys(cache).sort().reverse();
  if(!dates.includes(latest.date))dates.unshift(latest.date);
  let d=latest, active='all';
  const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const num=n=>n==null?'—':Number(n).toLocaleString('en-US');
  const tabs=document.getElementById('tabs'), q=document.getElementById('q'),
        sort=document.getElementById('sort'), daySel=document.getElementById('daySel');
  tabs.addEventListener('click',e=>{const b=e.target.closest('.tab');if(!b)return;active=b.dataset.key;draw();});
  q.addEventListener('input',draw); sort.addEventListener('change',draw);
  if(daySel){
    daySel.innerHTML=dates.map(x=>`<option value="${esc(x)}">${esc(x)}${x===dates[0]?'（最新）':''}</option>`).join('');
    daySel.addEventListener('change',()=>loadDay(daySel.value,true));
  }
  function loadDay(date,push){
    if(cache[date]){apply(cache[date],push);return;}
    fetch('archive/'+encodeURIComponent(date)+'.json').then(r=>r.json())
      .then(j=>{cache[date]=j;apply(j,push);}).catch(()=>{});
  }
  function apply(dayData,push){
    d=dayData;
    const cols=d.columns||[];
    active=cols[0]?.key||'all';
    document.title='GitHub 开源雷达 · '+d.date;
    document.getElementById('dateText').textContent='日期 '+d.date;
    document.getElementById('countText').textContent='当日 '+d.items.length+' 个新星 · 按日增 Star 排序';
    const okRuns=(d.runs||[]).filter(r=>r.status==='success').length;
    document.getElementById('scanText').textContent='扫描 '+okRuns+'/'+(d.runs||[]).length+' 栏目完成';
    tabs.innerHTML=cols.map(c=>`<button class="tab" data-key="${esc(c.key)}">${esc(c.title)} <small>(${c.count})</small></button>`).join('');
    if(daySel)daySel.value=d.date;
    if(push){try{history.replaceState(null,'','?date='+encodeURIComponent(d.date));}catch(e){}}
    draw();
  }
  function draw(){
    document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('active',b.dataset.key===active));
    const kw=q.value.trim().toLowerCase();
    const colTitle=(d.columns.find(c=>c.key===active)||{}).title;
    let rows=d.items.filter(r=>!colTitle||(r.columns||[]).includes(colTitle));
    if(kw)rows=rows.filter(r=>[r.full_name,r.description,r.content_zh.title_zh,r.content_zh.tagline_zh,r.content_zh.summary_zh,r.primary_category].join(' ').toLowerCase().includes(kw));
    rows.sort((a,b)=>sort.value==='created'?String(b.created_at||'').localeCompare(String(a.created_at||'')):sort.value==='stars_1d'?(b.stars_1d||0)-(a.stars_1d||0):sort.value==='stars_total'?(b.stars_total||0)-(a.stars_total||0):sort.value==='velocity'?(b.stars_velocity||0)-(a.stars_velocity||0):b.score_total-a.score_total);
    document.getElementById('grid').innerHTML=rows.map(r=>{
      const c=r.content_zh||{};
      const chips=[`<span class="chip">${esc(r.score_total)} 分 · ${esc(r.deploy_label)}</span>`,
        `<span class="chip">★ ${num(r.stars_total)}</span>`,
        r.stars_1d?`<span class="chip">今日 +${num(r.stars_1d)}</span>`:'',
        r.license_spdx&&r.license_spdx!=='NOASSERTION'?`<span class="chip">${esc(r.license_spdx)}</span>`:'',
        ...(r.fresh_reasons||[]).map(x=>`<span class="chip fresh">${esc(x)}</span>`),
        c.translation_status==='ai'?'<span class="chip fresh">中文精修</span>':''].filter(Boolean).join('');
      const bd=(r.breakdown||[]).filter(x=>x.score).slice(0,4).map(x=>`${esc(x.label)} ${x.score}/${x.max}`).join(' · ');
      return `<article class="card"><div class="card-top"><div><h2>${esc(c.title_zh||r.display_name)}</h2>
        <div class="slug">${esc(r.display_name)} · ${esc((r.columns||[]).join(' / '))}</div></div>
        <div class="score">${esc(r.score_total)}</div></div>
        <p class="tagline">${esc(c.tagline_zh)}</p>
        <p class="summary">${esc(c.summary_zh)}</p>
        <div class="chips">${chips}</div>
        <div class="details"><b>新建时间：</b>${esc(String(r.created_at||'—').slice(0,10))}（${r.age_days==null?'未知':r.age_days<=0?'今日':r.age_days+' 天前'}）<br>
        <b>亮点与来源：</b>${esc(c.highlights_zh||r.source_summary||'—')}<br>
        <b>评分依据：</b>${esc(bd||'—')}<br>
        <b>边界：</b>${esc(r.caveats||'—')}<br>
        <b>验证建议：</b>${esc(r.test_material_hint||'—')}</div>
        <div class="links"><a href="${esc(r.html_url)}" target="_blank" rel="noopener">打开 GitHub 仓库 ↗</a>
        ${r.latest_release_tag?`<span>版本 ${esc(r.latest_release_tag)}</span>`:''}
        <span>${esc(r.source_summary||'')}</span></div></article>`;
    }).join('')||'<p>该栏目暂无符合条件的仓库。</p>';
  }
  const want=new URLSearchParams(location.search).get('date');
  if(want&&want!==latest.date&&dates.includes(want))loadDay(want,false);
  else apply(latest,false);
});
"""


if __name__ == '__main__':
    main()
