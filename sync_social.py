#!/usr/bin/env python3
"""Worker externo de sync social pra Factor Finance.

Por que existe: Reddit bloqueia agressivamente IPs de cloud servers (Fly em GRU,
AWS, GCP) com 403/429. GitHub Actions runners têm pool diverso de IPs Azure que
não estão na blacklist agressiva, viabilizando coleta gratuita.

Como funciona:
1. Roda em GitHub Actions (cron 30min)
2. Coleta posts de Reddit (JSON + RSS) + Pullpush (fallback) + HackerNews
3. POST resultado pro endpoint /api/social/ingest do Fly autenticado por token

Sem deps: usa só urllib (stdlib). Roda em qualquer Python 3.10+.

Setup (no GitHub):
- Secret: FACTOR_INGEST_URL = https://factorfinance.fly.dev/api/social/ingest
- Secret: FACTOR_INGEST_TOKEN = <token gerado · igual ao Fly secret>
"""
from __future__ import annotations
import json
import os
import random
import sys
import time
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET


# ============= CONFIG =============
FACTOR_URL = os.environ.get("FACTOR_INGEST_URL", "").strip()
FACTOR_TOKEN = os.environ.get("FACTOR_INGEST_TOKEN", "").strip()

if not FACTOR_URL or not FACTOR_TOKEN:
    print("ERRO: FACTOR_INGEST_URL e FACTOR_INGEST_TOKEN são obrigatórios")
    sys.exit(1)

SUBS_REDDIT = [
    "InvestimentosBrasil", "farialimabets", "financas", "investimentos",
    "RendaFixa", "wallstreetbets", "stocks", "investing", "ValueInvesting",
    "CryptoCurrency", "Bitcoin", "ethereum",
]

# User-Agents rotativos · GitHub Actions sees less rate-limit
HEADERS_LIST = [
    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"},
    {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15"},
    {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"},
]


# ============= FETCH REDDIT =============
def fetch_reddit_json(sub: str, sort: str = "new", limit: int = 50) -> list[dict]:
    """Reddit JSON via 3 hosts (mirror) com User-Agent rotativo."""
    hosts = [
        f"https://www.reddit.com/r/{sub}/{sort}.json?limit={limit}&raw_json=1",
        f"https://old.reddit.com/r/{sub}/{sort}.json?limit={limit}&raw_json=1",
        f"https://np.reddit.com/r/{sub}/{sort}.json?limit={limit}&raw_json=1",
    ]
    for url in hosts:
        try:
            headers = dict(random.choice(HEADERS_LIST))
            headers["Accept"] = "application/json"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    raw = gzip.decompress(raw)
                data = json.loads(raw.decode("utf-8"))
            children = data.get("data", {}).get("children", [])
            out = []
            for c in children:
                d = c.get("data", {})
                if d.get("stickied"):
                    continue
                out.append({
                    "plataforma": "reddit",
                    "post_id": d.get("id"),
                    "sub_canal": sub,
                    "autor": d.get("author") or "",
                    "titulo": d.get("title") or "",
                    "selftext": (d.get("selftext") or "")[:500],
                    "url": "https://reddit.com" + (d.get("permalink") or ""),
                    "score": d.get("score") or 0,
                    "n_comentarios": d.get("num_comments") or 0,
                    "ts": int(d.get("created_utc") or 0),
                })
            return out
        except Exception as e:
            print(f"  [Reddit JSON {sub}] {url[:50]}... falhou: {e}")
            continue
    return []


def fetch_reddit_rss(sub: str, sort: str = "new") -> list[dict]:
    """Fallback RSS · Reddit fornece feed Atom público."""
    url = f"https://www.reddit.com/r/{sub}/{sort}.rss?limit=50"
    try:
        headers = dict(random.choice(HEADERS_LIST))
        headers["Accept"] = "application/rss+xml, application/xml, */*"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            xml_text = r.read().decode("utf-8", errors="ignore")
        ns = {"a": "http://www.w3.org/2005/Atom"}
        root = ET.fromstring(xml_text)
        out = []
        for entry in root.findall("a:entry", ns):
            titulo = (entry.findtext("a:title", default="", namespaces=ns) or "").strip()
            link_el = entry.find("a:link", ns)
            link = link_el.attrib.get("href", "") if link_el is not None else ""
            autor_el = entry.find("a:author/a:name", ns)
            autor = autor_el.text if autor_el is not None else ""
            pub = entry.findtext("a:published", default="", namespaces=ns) or ""
            id_el = entry.findtext("a:id", default="", namespaces=ns) or link
            ts = 0
            try:
                from datetime import datetime
                ts = int(datetime.fromisoformat(pub.replace("Z", "+00:00")).timestamp()) if pub else 0
            except Exception:
                pass
            post_id = (id_el.split("/")[-1] if "/" in id_el else id_el)[-12:].strip()
            if titulo and post_id:
                out.append({
                    "plataforma": "reddit",
                    "post_id": post_id,
                    "sub_canal": sub,
                    "autor": autor,
                    "titulo": titulo,
                    "selftext": "",
                    "url": link,
                    "score": 0,
                    "n_comentarios": 0,
                    "ts": ts or int(time.time()),
                })
        return out
    except Exception as e:
        print(f"  [Reddit RSS {sub}] erro: {e}")
        return []


def fetch_pullpush(sub: str, limit: int = 50) -> list[dict]:
    """Pullpush.io · arquivo público de Reddit · funciona quando Reddit bloqueia."""
    url = f"https://api.pullpush.io/reddit/search/submission?subreddit={sub}&size={limit}&sort=desc&sort_type=created_utc"
    try:
        headers = dict(random.choice(HEADERS_LIST))
        headers["Accept"] = "application/json"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=25) as r:
            data = json.loads(r.read().decode("utf-8"))
        items = data.get("data") or []
        out = []
        for d in items:
            if d.get("stickied"):
                continue
            out.append({
                "plataforma": "reddit",
                "post_id": d.get("id"),
                "sub_canal": sub,
                "autor": d.get("author") or "",
                "titulo": d.get("title") or "",
                "selftext": (d.get("selftext") or "")[:500],
                "url": "https://reddit.com" + (d.get("permalink") or f"/r/{sub}"),
                "score": d.get("score") or d.get("ups") or 0,
                "n_comentarios": d.get("num_comments") or 0,
                "ts": int(d.get("created_utc") or 0),
            })
        return out
    except Exception as e:
        print(f"  [Pullpush {sub}] erro: {e}")
        return []


def fetch_hackernews() -> list[dict]:
    """HackerNews via Algolia · sem chave · busca posts financeiros/tech 48h."""
    desde = int(time.time()) - 48 * 3600
    keywords = ["stock", "bitcoin", "ethereum", "trading", "earnings", "tesla", "nvidia"]
    chaves_filtro = (
        "stock", "stocks", "investing", "earnings", "ipo", "fed", "inflation",
        "bitcoin", "ethereum", "crypto", "dividend", "etf", "trading",
    )
    posts = []
    seen_ids = set()
    for kw in keywords:
        try:
            url = f"https://hn.algolia.com/api/v1/search?tags=story&query={urllib.parse.quote(kw)}&numericFilters=created_at_i>{desde}&hitsPerPage=30"
            req = urllib.request.Request(url, headers={"User-Agent": "FactorFinance/2.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            for hit in data.get("hits", []):
                obj_id = str(hit.get("objectID") or "")
                if obj_id in seen_ids:
                    continue
                seen_ids.add(obj_id)
                titulo = hit.get("title") or hit.get("story_title") or ""
                if not titulo:
                    continue
                t_low = titulo.lower()
                if not any(c in t_low for c in chaves_filtro):
                    continue
                posts.append({
                    "plataforma": "hackernews",
                    "post_id": obj_id[:32],
                    "sub_canal": "HackerNews",
                    "autor": hit.get("author") or "hn",
                    "titulo": titulo,
                    "selftext": "",
                    "url": hit.get("url") or f"https://news.ycombinator.com/item?id={obj_id}",
                    "score": int(hit.get("points") or 0),
                    "n_comentarios": int(hit.get("num_comments") or 0),
                    "ts": int(hit.get("created_at_i") or 0),
                })
        except Exception as e:
            print(f"  [HN {kw}] erro: {e}")
            continue
    return posts


# ============= POST INGEST =============
def post_ingest(posts: list[dict]) -> dict:
    """Manda lote pro Fly em chunks de 500."""
    total_inseridos = 0
    total_recebidos = 0
    total_com_ticker = 0
    chunks = [posts[i:i+500] for i in range(0, len(posts), 500)]
    for i, chunk in enumerate(chunks):
        body = json.dumps({"posts": chunk}).encode("utf-8")
        req = urllib.request.Request(
            FACTOR_URL,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Ingest-Token": FACTOR_TOKEN,
                "User-Agent": "FactorSync-Worker/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                resp = json.loads(r.read().decode("utf-8"))
            print(f"  chunk {i+1}/{len(chunks)}: recebidos={resp.get('recebidos')} inseridos={resp.get('inseridos')} com_ticker={resp.get('com_ticker')}")
            total_inseridos += resp.get("inseridos", 0)
            total_recebidos += resp.get("recebidos", 0)
            total_com_ticker += resp.get("com_ticker", 0)
        except Exception as e:
            print(f"  ERRO chunk {i+1}: {e}")
    return {
        "recebidos": total_recebidos,
        "inseridos": total_inseridos,
        "com_ticker": total_com_ticker,
    }


# ============= MAIN =============
def main():
    inicio = time.time()
    print(f"=== Factor Social Sync · {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())} ===")

    todos_posts = []
    seen_ids = set()  # dedup intra-batch (cross-sub)
    sub_resultado = {}

    # 1. Reddit (cascata: JSON → RSS → Pullpush)
    print("\n[1/2] Reddit · 12 subs")
    for sub in SUBS_REDDIT:
        posts_sub = []
        # Tenta JSON primeiro (mais rico · score, comentários)
        for sort in ("new", "hot"):
            posts = fetch_reddit_json(sub, sort=sort, limit=50)
            if posts:
                posts_sub.extend(posts)
            else:
                # Fallback RSS
                posts = fetch_reddit_rss(sub, sort=sort)
                if posts:
                    posts_sub.extend(posts)
                else:
                    # Fallback final · Pullpush
                    posts = fetch_pullpush(sub, limit=50)
                    posts_sub.extend(posts)
                    break  # se Pullpush funcionou, pula 2º sort
            time.sleep(1.5)  # spread

        # Dedup intra-sub
        for p in posts_sub:
            key = f"{p.get('plataforma')}:{p.get('post_id')}"
            if key in seen_ids:
                continue
            seen_ids.add(key)
            todos_posts.append(p)
        sub_resultado[sub] = len([p for p in posts_sub if f"{p.get('plataforma')}:{p.get('post_id')}" in seen_ids])
        print(f"  r/{sub}: {sub_resultado[sub]} posts")

    # 2. HackerNews
    print("\n[2/2] HackerNews · 7 keywords")
    hn = fetch_hackernews()
    for p in hn:
        key = f"{p.get('plataforma')}:{p.get('post_id')}"
        if key in seen_ids:
            continue
        seen_ids.add(key)
        todos_posts.append(p)
    print(f"  HackerNews: {len(hn)} posts")

    print(f"\n=== Total coletado: {len(todos_posts)} posts ===")
    if not todos_posts:
        print("WARN: nenhum post coletado · todas as fontes falharam")
        sys.exit(2)

    # 3. POST pro Fly
    print(f"\nEnviando pra {FACTOR_URL}...")
    resultado = post_ingest(todos_posts)

    duracao = time.time() - inicio
    print(f"\n=== Concluído em {duracao:.1f}s ===")
    print(f"Recebidos: {resultado['recebidos']}")
    print(f"Inseridos (novos): {resultado['inseridos']}")
    print(f"Com ticker: {resultado['com_ticker']}")
    sys.exit(0)


if __name__ == "__main__":
    main()
