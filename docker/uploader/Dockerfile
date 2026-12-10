# Runtime for scripts/drive_sync.py: Python + requests + rclone. The script itself
# is bind-mounted from ./scripts, so editing it never needs a rebuild.
FROM python:3.12-alpine
RUN apk add --no-cache rclone \
 && pip install --no-cache-dir "requests>=2.31"
