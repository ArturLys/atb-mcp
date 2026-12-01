# Boots cleanly without credentials so MCP registries can introspect tools.
# Pass ATB_CITY_ID / ATB_SHOP_ID / ATB_TOKEN (or mount ~/.config/atb/session.json)
# at runtime for personalized store lookup, cart management, and receipts.
FROM python:3.11-slim
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY . /app
RUN pip install --no-cache-dir .
ENTRYPOINT ["atb-mcp"]
