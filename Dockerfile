FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra azure
COPY checker ./checker
COPY gateway ./gateway
COPY packs ./packs
COPY eval ./eval
# Not root: the gateway listens on 2525 and Container Apps maps 25 to it.
RUN useradd --uid 10001 gw
USER gw
EXPOSE 2525
CMD ["/app/.venv/bin/python", "-m", "gateway"]
