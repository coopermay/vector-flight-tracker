FROM python:3.12-slim
# curl does the upstream fetches (see server.py)
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY index.html server.py passengers.csv apple-touch-icon.png ./
ENV HOST=0.0.0.0 PORT=8787
EXPOSE 8787
USER nobody
CMD ["python3", "server.py"]
