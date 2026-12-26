FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    xvfb \
    xauth \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libcups2 \
    libxkbcommon0 \
    libatspi2.0-0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libgbm1 \
    libpango-1.0-0 \
    libcairo2 \
    libasound2 \
    libnss3 \
    libnspr4 \
    libxshmfence1 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY data/migrations/ ./data/migrations/
COPY data/seed_places.py ./data/seed_places.py

RUN pip install --no-cache-dir -e ".[solver]" \
    && python -m patchright install chromium

VOLUME ["/var/lib/aviapars"]

CMD ["sh", "-c", "python -m aviapars.db.migrate && python data/seed_places.py && python -m aviapars"]
