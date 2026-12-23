FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app
RUN pip install --no-cache-dir requests
COPY main.py spotify.py stores.py state.py notify.py /app/

# Unhealthy when no Spotify source has answered for five minutes.
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s \
    CMD python -c "import os,sys,time; sys.exit(time.time()-os.path.getmtime('/app/data/heartbeat') > 300)"

CMD ["python", "main.py"]
