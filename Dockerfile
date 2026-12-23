# hardening TODO: pin to a digest (e.g. python:3.12-slim@sha256:...)
FROM python:3.12-slim

# Run as a non-root user with a fixed UID. The /data volume is a bind-mounted
# host dir, so the host dir must be chown'd to this UID (see DEPLOY.md Step 3).
RUN useradd -u 10001 -r -s /usr/sbin/nologin appuser

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Explicit allowlist on purpose (never `*.py`). Every local module app.py
# imports must be listed here — tests/test_dockerfile.py fails fast if one is
# missing, because a missing module only surfaces as a crash-loop on the box.
COPY app.py db.py maps.py extraction.py line_finder.py schema.sql ./
COPY templates/ templates/
COPY static/ static/
# scripts/ carries the staging seed helper (scripts/seed_staging.py), invoked via
# `docker compose ... exec staging-app python scripts/seed_staging.py --reset`.
# It also carries scripts/photo_match_failures.py (reads the extraction failure log).
COPY scripts/ scripts/

COPY entrypoint.sh .
RUN chmod +x entrypoint.sh

# Ensure /app and the /data mount point are owned by the non-root user so the
# container can write the SQLite DB and any app files.
RUN mkdir -p /data && chown -R appuser:appuser /app /data

EXPOSE 8080

USER appuser

ENTRYPOINT ["./entrypoint.sh"]
