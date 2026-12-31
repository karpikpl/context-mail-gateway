FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra azure
# Nothing installs packages at run time: uv built the environment above, so pip leaves the image.
RUN python -m pip uninstall -y pip
COPY checker ./checker
COPY gateway ./gateway
COPY packs ./packs
COPY eval ./eval
# The commit the image was built from, logged at start ("build <commit>"). azd passes it (azure.yaml).
ARG GIT_COMMIT=unknown
ENV GIT_COMMIT=$GIT_COMMIT
# Not root: the gateway listens on 2525 and Container Apps maps 25 to it.
RUN useradd --uid 10001 gw
USER gw
EXPOSE 2525
CMD ["/app/.venv/bin/python", "-m", "gateway"]
