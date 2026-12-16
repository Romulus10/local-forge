FROM paulgauthier/aider-full:latest

USER root
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL "https://github.com/tsl0922/ttyd/releases/latest/download/ttyd.$(uname -m)" -o /usr/local/bin/ttyd \
    && chmod +x /usr/local/bin/ttyd \
    && printf '%s\n' '- Never run `git diff --cached` (or `git diff —cached`). Use `git diff` or `git status` instead.' > /root/.aider.conventions.md
