# Common workspace image (spec 13.6): devhub/base + every template's starter
# with dependencies pre-installed under /opt/starters/<template-id>. The
# portal copies the requested starter into the project directory at
# provisioning time, so any template works without a per-template image.
FROM devhub/base:latest

COPY templates/ /opt/starters-src/

RUN set -eux; \
    for src in /opt/starters-src/*/; do \
      id="$(basename "$src")"; \
      dest="/opt/starters/$id"; \
      mkdir -p "$dest"; \
      cp -a "$src/starter/." "$dest/"; \
      if [ -f "$dest/package.json" ]; then (cd "$dest" && npm install --no-audit --no-fund); fi; \
      if [ -f "$dest/frontend/package.json" ]; then (cd "$dest/frontend" && npm install --no-audit --no-fund); fi; \
      if [ -f "$dest/requirements.txt" ]; then pip install --no-cache-dir --break-system-packages -r "$dest/requirements.txt"; fi; \
      if [ -f "$dest/backend/requirements.txt" ]; then pip install --no-cache-dir --break-system-packages -r "$dest/backend/requirements.txt"; fi; \
      rm -rf "$dest/.git"; \
    done; \
    rm -rf /opt/starters-src; \
    chown -R dev:dev /opt/starters

EXPOSE 4096 5173 8000
