# Runtime for the scripts the stack runs (drive_sync.py, watchlist_sync.py):
# Python + requests + rclone. Scripts are bind-mounted from ./scripts, so editing
# one never needs a rebuild.
FROM python:3.12-alpine
RUN apk add --no-cache rclone \
 && pip install --no-cache-dir "requests>=2.31"
