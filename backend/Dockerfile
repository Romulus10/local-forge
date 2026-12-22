FROM node:22-bookworm-slim AS node_base
FROM mcr.microsoft.com/dotnet/sdk:8.0-bookworm-slim AS dotnet8_base
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS dotnet10_base

FROM python:3.12-slim-bookworm

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ripgrep \
    build-essential \
    ca-certificates \
    libicu72 \
    libssl3 \
    zlib1g \
    libkrb5-3 \
    openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*' \
    && git config --system core.preloadIndex true \
    && git config --system core.untrackedCache true

# Node.js 22 LTS, npm/npx, and global TypeScript and ESLint tools
COPY --from=node_base /usr/local/bin/node /usr/local/bin/node
COPY --from=node_base /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && npm install -g typescript eslint \
    && npm cache clean --force

# .NET 8.0 LTS + .NET 10.0 LTS SDKs side-by-side (copy 10.0 second so the newer host muxer wins)
COPY --from=dotnet8_base /usr/share/dotnet /usr/share/dotnet
COPY --from=dotnet10_base /usr/share/dotnet /usr/share/dotnet
RUN ln -sf /usr/share/dotnet/dotnet /usr/local/bin/dotnet

ENV DOTNET_ROOT=/usr/share/dotnet \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1 \
    NUGET_XMLDOC_MODE=skip \
    PYTHONUNBUFFERED=1

COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-dev.txt

COPY app ./app
RUN python -m compileall -q app

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
