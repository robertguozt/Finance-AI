import yfinance as yf
import requests
import re
import sys
import os
import psycopg2
from psycopg2.extras import Json
import math
from datetime import date, datetime, timezone

# bench
CALL_COUNTS = {"yfinance": 0, "alpha_vantage": 0, "newsapi": 0}

ALPHA_VANTAGE_URL = "https://www.alphavantage.co/query"
FUNDAMENTALS_CACHE_DAYS = 7

# --- Import ML/Vector libraries ---
try:
    from sentence_transformers import SentenceTransformer
    import faiss
    import numpy as np
    import nltk
    from nltk.tokenize import sent_tokenize
except ImportError:
    print("Error: One or more required libraries are not installed.")
    pass 

# --- Download NLTK data ---
def download_nltk_data():
    resources = [
        ("punkt", "tokenizers/punkt"),
        ("punkt_tab", "tokenizers/punkt_tab"),
    ]

    for package_name, resource_path in resources:
        try:
            nltk.data.find(resource_path)
        except (LookupError, OSError):
            print(f"NLTK '{package_name}' resource not found. Downloading...")
            success = nltk.download(package_name, quiet=True)

            if not success:
                raise RuntimeError(
                    f"Could not download NLTK resource: {package_name}"
                )

# --- Global var ---
embedding_model = None

def load_embedding_model():
    global embedding_model
    if embedding_model is None:
        print("Loading embedding model...")
        try:
            embedding_model = SentenceTransformer('all-MiniLM-L6-v2')
            print("Embedding model loaded.")
        except Exception as e:
            print(f"Error loading embedding model: {e}")

# --- 1. Data Fetching ---
def _number_or_none(value):
    if value in (None, "", "None", "-", "N/A"):
        return None

    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _normalize_sector(raw_sector):
    if not raw_sector:
        return None

    sector_map = {
        "TECHNOLOGY": "Technology",
        "FINANCE": "Finance",
        "FINANCIAL SERVICES": "Finance",
        "HEALTHCARE": "Healthcare",
        "CONSUMER CYCLICAL": "Consumer",
        "CONSUMER DEFENSIVE": "Consumer",
        "ENERGY": "Energy",
        "INDUSTRIALS": "Industrial",
    }

    normalized_key = str(raw_sector).strip().upper()
    return sector_map.get(normalized_key, str(raw_sector).title())


def _load_cached_fundamentals_data(ticker_symbol):
    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        return None, False, None

    conn = None

    try:
        conn = psycopg2.connect(database_url)

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    provider_data,
                    updated_at >= NOW() - INTERVAL '7 days' AS is_fresh
                FROM fundamentals
                WHERE ticker = %s
                  AND provider_data IS NOT NULL
                """,
                (ticker_symbol,),
            )
            cache_row = cur.fetchone()

            cur.execute(
                """
                SELECT close, trade_date
                FROM prices
                WHERE ticker = %s
                ORDER BY trade_date DESC
                LIMIT 1
                """,
                (ticker_symbol,),
            )
            price_row = cur.fetchone()

        cached_data = cache_row[0] if cache_row else None
        is_fresh = bool(cache_row[1]) if cache_row else False
        latest_price = float(price_row[0]) if price_row else None
        price_date = price_row[1] if price_row else None

        if isinstance(price_date, datetime):
            price_date = price_date.date()

        if cached_data:
            quote_price = _number_or_none(cached_data.get("_CachedCurrentPrice"))

            try:
                quote_date = date.fromisoformat(cached_data.get("_CachedPriceDate"))
            except (TypeError, ValueError):
                quote_date = None

            if quote_price is not None and (
                    latest_price is None
                    or (
                            quote_date is not None
                            and price_date is not None
                            and quote_date > price_date
                    )
            ):
                latest_price = quote_price

        return cached_data, is_fresh, latest_price

    except Exception as error:
        print(f"Error reading fundamentals cache: {error}")
        return None, False, None

    finally:
        if conn is not None:
            conn.close()


def _save_fundamentals_data(ticker_symbol, provider_data):
    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        print("DATABASE_URL is not configured; skipping fundamentals cache.")
        return

    raw_market_cap = _number_or_none(
        provider_data.get("MarketCapitalization")
    )
    market_cap = int(raw_market_cap) if raw_market_cap is not None else None
    sector = _normalize_sector(provider_data.get("Sector"))

    conn = None

    try:
        conn = psycopg2.connect(database_url)

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO fundamentals (
                    ticker,
                    sector,
                    market_cap,
                    provider,
                    provider_data,
                    updated_at
                )
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (ticker)
                DO UPDATE SET
                    sector = COALESCE(
                        EXCLUDED.sector,
                        fundamentals.sector
                    ),
                    market_cap = COALESCE(
                        EXCLUDED.market_cap,
                        fundamentals.market_cap
                    ),
                    provider = EXCLUDED.provider,
                    provider_data = EXCLUDED.provider_data,
                    updated_at = NOW()
                """,
                (
                    ticker_symbol,
                    sector,
                    market_cap,
                    "yfinance",
                    Json(provider_data),
                ),
            )

        conn.commit()
        print(f"Saved yfinance fundamentals for {ticker_symbol}.")

    except Exception as error:
        if conn is not None:
            conn.rollback()

        print(f"Error saving fundamentals cache: {error}")

    finally:
        if conn is not None:
            conn.close()


def _build_fundamentals(provider_data, current_price):
    fundamentals = {}

    if current_price is not None:
        fundamentals["Current Price"] = current_price

    field_map = {
        "Market Cap": "MarketCapitalization",
        "P/E Ratio (Trailing)": "TrailingPE",
        "P/E Ratio (Forward)": "ForwardPE",
        "Price-to-Book (P/B)": "PriceToBookRatio",
        "PEG Ratio": "PEGRatio",
        "Dividend Yield": "DividendYield",
        "Earnings per Share (EPS)": "EPS",
        "Return on Equity (ROE)": "ReturnOnEquityTTM",
        "52 Week High": "52WeekHigh",
        "52 Week Low": "52WeekLow",
    }

    for display_name, provider_name in field_map.items():
        value = _number_or_none(provider_data.get(provider_name))

        if value is not None:
            if display_name == "Market Cap":
                fundamentals[display_name] = int(value)
            else:
                fundamentals[display_name] = value

    sector = _normalize_sector(provider_data.get("Sector"))

    if sector:
        fundamentals["Sector"] = sector

    return fundamentals


def get_fundamentals(ticker_symbol, refresh=False):
    ticker_symbol = ticker_symbol.strip().upper()
    cached_data, _, stored_price = _load_cached_fundamentals_data(
        ticker_symbol
    )

    if not refresh:
        if not cached_data:
            return {}, "No cached fundamental data is available yet."

        print(f"Using Neon fundamentals for {ticker_symbol}.")
        return (
            _build_fundamentals(cached_data, stored_price),
            cached_data.get("Description")
            or "No company summary was provided.",
        )

    try:
        print(f"Fetching yfinance fundamentals for {ticker_symbol}...")
        CALL_COUNTS["yfinance"] = CALL_COUNTS.get("yfinance", 0) + 1

        info = yf.Ticker(ticker_symbol).info
        if not isinstance(info, dict) or not info:
            raise RuntimeError("yfinance returned no company data")

        field_map = {
            "MarketCapitalization": "marketCap",
            "TrailingPE": "trailingPE",
            "ForwardPE": "forwardPE",
            "PriceToBookRatio": "priceToBook",
            "PEGRatio": "trailingPegRatio",
            "EPS": "trailingEps",
            "ReturnOnEquityTTM": "returnOnEquity",
            "52WeekHigh": "fiftyTwoWeekHigh",
            "52WeekLow": "fiftyTwoWeekLow",
        }

        provider_data = {
            target: _number_or_none(info.get(source))
            for target, source in field_map.items()
        }

        if provider_data["PEGRatio"] is None:
            provider_data["PEGRatio"] = _number_or_none(
                info.get("pegRatio")
            )

        quote_price = _number_or_none(info.get("currentPrice"))
        if quote_price is None:
            quote_price = _number_or_none(
                info.get("regularMarketPrice")
            )

        current_price = (
            quote_price if quote_price is not None else stored_price
        )

        dividend_yield = _number_or_none(
            info.get("trailingAnnualDividendYield")
        )
        if dividend_yield is None and current_price:
            dividend_rate = _number_or_none(
                info.get("dividendRate")
            )
            if dividend_rate is not None:
                dividend_yield = dividend_rate / current_price

        provider_data["DividendYield"] = dividend_yield
        provider_data["Sector"] = info.get("sector")
        provider_data["Description"] = info.get(
            "longBusinessSummary"
        )
        provider_data["_CachedCurrentPrice"] = quote_price

        quote_timestamp = _number_or_none(
            info.get("regularMarketTime")
        )
        if (
                quote_price is not None
                and quote_timestamp is not None
                and 0 < quote_timestamp < 4_000_000_000
        ):
            provider_data["_CachedPriceDate"] = (
                datetime.fromtimestamp(
                    quote_timestamp, tz=timezone.utc
                )
                .date()
                .isoformat()
            )


        if not any(
            provider_data[key] is not None
            for key in (
                "MarketCapitalization",
                "TrailingPE",
                "EPS",
                "52WeekHigh",
            )
        ):
            raise RuntimeError(
                "yfinance returned no usable financial metrics"
            )

        _save_fundamentals_data(ticker_symbol, provider_data)

        fundamentals = _build_fundamentals(
            provider_data, current_price
        )
        summary = (
            provider_data["Description"]
            or "No company summary was provided."
        )
        return fundamentals, summary

    except Exception as error:
        print(f"Error fetching yfinance fundamentals: {error}")

        if cached_data:
            print(f"Using cached fundamentals for {ticker_symbol}.")
            return (
                _build_fundamentals(cached_data, stored_price),
                cached_data.get("Description")
                or "No company summary was provided.",
            )

        return {}, "Error fetching company summary."

def get_news(ticker_symbol, api_key, num_articles=20):
    if not api_key:
        print("Error: No NewsAPI key provided.")
        return []

    base_url = "https://newsapi.org/v2/everything"
    params = {
        'q': ticker_symbol,
        'apiKey': api_key,
        'language': 'en',
        'sortBy': 'publishedAt',
        'pageSize': num_articles
    }
    
    try:
        print(f"Fetching news for {ticker_symbol}...")
        CALL_COUNTS["newsapi"] += 1
        response = requests.get(base_url, params=params, timeout=10) # Add timeout
        response.raise_for_status()
        data = response.json()
        if data.get('status') == 'ok':
            articles = data.get('articles', [])
            return articles
        else:
            print(f"Error from NewsAPI: {data.get('message')}")
            return []
            
    except Exception as e:
        print(f"Error fetching news: {e}")
        return []
        
    return []

# --- 2. RAG Processing ---
def process_and_embed(news_articles, summary_text, ticker=""):
    global embedding_model
    if embedding_model is None:
        load_embedding_model()
        
    if embedding_model is None:
        print("Embedding model not loaded. Skipping RAG.")
        return None, [], []

    text_chunks = []
    metadata = []
    
    # Process Summary
    if summary_text and summary_text != 'No summary available.':
        try:
            summary_sentences = sent_tokenize(summary_text)
            for i in range(0, len(summary_sentences), 3):
                chunk = " ".join(summary_sentences[i:i+3])
                text_chunks.append(chunk)
                metadata.append({
                    'source': f"{ticker} Business Summary",
                    'date': 'N/A',
                    'url': '#' 
                })
        except Exception as e:
             print(f"Error tokenizing summary: {e}")

    # Process News
    for article in news_articles:
        content = article.get('description', '') or article.get('content', '')
        if not content:
            continue
        
        content = re.sub(r'\[\+\d+ chars\]$', '', content)
        content = re.sub(r'\s+', ' ', content).strip()
        
        if not content:
            continue
        
        try:
            sentences = sent_tokenize(content)
            for i in range(0, len(sentences), 4):
                chunk = " ".join(sentences[i:i+4])
                text_chunks.append(chunk)
                metadata.append({
                    'source': article.get('source', {}).get('name', 'Unknown'),
                    'date': article.get('publishedAt', 'Unknown')[:10],
                    'url': article.get('url', '#')
                })
        except Exception as e:
             # print(f"Error processing article: {e}") 
             pass

    if not text_chunks:
        return None, [], []

    try:
        embeddings = embedding_model.encode(text_chunks, show_progress_bar=False)
        
        if embeddings.dtype != 'float32':
            embeddings = embeddings.astype('float32')
            
        dimension = embeddings.shape[1]
        index = faiss.IndexFlatL2(dimension)
        index.add(embeddings)
        
        return index, text_chunks, metadata
        
    except Exception as e:
        print(f"Error creating FAISS index: {e}")
        return None, [], []
