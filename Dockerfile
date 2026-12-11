# Free-host option (Render/Fly): docker build, then set secrets as host env vars, never in files:
#   VAPI_WEBHOOK_SECRET, GUESTY_CLIENT_ID, GUESTY_CLIENT_SECRET, ENSO_USER, ENSO_PASSWORD   (SEND_ENABLED stays unset = dry run)
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends bash curl jq && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py events.py property_pack.py property_pack.json property_static.json reslookup.py enso_client.py august_client.py feed_store.py grocery.py walmart_access.py guest_email.py place_links.json troubleshooting.json dallas_memory.py ./
COPY gapi.sh /app/gapi.sh
ENV GAPI=/app/gapi.sh BIND=0.0.0.0 PORT=10000 MESSAGES_LOG=/tmp/messages.jsonl GUESTY_TOKEN_DIR=/tmp/guesty
CMD ["python3", "server.py"]
