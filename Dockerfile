# Boots without credentials so registries can list the tools.
# At runtime pass ATB_SHOP_ID / ATB_TOKEN or mount ~/.config/atb/session.json.
FROM python:3.13-slim
WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir .
ENTRYPOINT ["atb-mcp"]
