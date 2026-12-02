import os
import time
import psycopg2
import yfinance as yf
from dotenv import load_dotenv
from pathlib import Path

load_dotenv(Path(__file__).with_name(".env"))

TICKER_LIMIT = 50
DELAY_SECONDS = 3.0

DATABASE_URL = os.environ.get("DATABASE_URL")


def backfill_fundamentals():
    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()

    cur.execute(
        """
        SELECT DISTINCT tf.ticker
        FROM ticker_features tf
        LEFT JOIN fundamentals f ON f.ticker = tf.ticker
        WHERE f.sector IS NULL
           OR BTRIM(f.sector) = ''
           OR LOWER(f.sector) = 'unknown'
        ORDER BY tf.ticker
        LIMIT %s
        """,
        (TICKER_LIMIT,),
    )

    tickers = [row[0] for row in cur.fetchall()]
    print(f"Found {len(tickers)} tickers to enrich.")

    for ticker in tickers:
        try:
            print(f"Fetching fundamentals for {ticker}...")

            info = yf.Ticker(ticker).info

            sector = info.get("sector")
            if sector:
                sector = {
                    "financial services": "Finance",
                    "consumer cyclical": "Consumer",
                    "consumer defensive": "Consumer",
                    "industrials": "Industrial",
                }.get(sector.strip().lower(), sector.strip().title())
            market_cap = info.get("marketCap")

            if not sector:
                print(f"  Skipped {ticker}: no sector returned.")
                continue

            cur.execute(
                """
                INSERT INTO fundamentals (ticker, sector, market_cap)
                VALUES (%s, %s, %s)
                ON CONFLICT (ticker)
                DO UPDATE SET
                    sector = EXCLUDED.sector,
                    market_cap = COALESCE(
                        EXCLUDED.market_cap,
                        fundamentals.market_cap
                    )
                """,
                (
                    ticker,
                    sector,
                    int(market_cap) if market_cap else None,
                ),
            )

            conn.commit()
            print(f"  Saved {ticker}: {sector}")

        except Exception as error:
            conn.rollback()
            print(f"  Failed {ticker}: {error}")

        time.sleep(DELAY_SECONDS)

    cur.close()
    conn.close()


if __name__ == "__main__":
    backfill_fundamentals()